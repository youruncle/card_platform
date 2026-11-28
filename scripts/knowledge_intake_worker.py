#!/usr/bin/env python3
"""Freeze knowledge intake pilots and run bounded public-card acquisition.

Run in the cloud API environment. The staged pilot captures candidate evidence.
The legacy run/review/export commands retain their existing audit gates.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api/src'))
import card_platform  # noqa: E402
# Permit an immutable standalone worker bundle to reuse the installed API package.
worker_package = str(ROOT / 'apps/api/src/card_platform')
if worker_package not in card_platform.__path__:
    card_platform.__path__.insert(0, worker_package)

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from card_platform.config import get_settings  # noqa: E402
from card_platform.knowledge_card_catalog import ScopedCardCatalog  # noqa: E402
from card_platform.knowledge_intake_queue import IntakeQueue  # noqa: E402
from card_platform.knowledge_intake_sources import CardHobbyImageSource, content_hash  # noqa: E402
from card_platform.knowledge_intake_worker import export_assets, plan_targets  # noqa: E402


def publication(connection, *, include_revision=False, lock=False):
    lock_clause = 'FOR SHARE OF kw' if lock else ''
    row = connection.execute('''SELECT kv.id,kv.version_number,kv.checksum,kw.revision,
        (SELECT jsonb_agg(e) FROM jsonb_array_elements(kv.snapshot::jsonb->'entities') e
         WHERE e->>'entity_type'='product') products
        FROM knowledge_workspace kw JOIN knowledge_version kv ON kv.id=kw.published_version_id
        WHERE kw.name='Card Platform' ''' + lock_clause).fetchone()
    if not row:
        raise ValueError('cloud_published_knowledge_missing')
    products = row.pop('products')
    row['id'] = str(row['id'])
    if not include_revision:
        row.pop('revision')
    return row, products


def pilot_scope(plan, *, product_ids, cutoff, owner, pages, max_items, max_images, delay,
                document_sources=None):
    if cutoff.utcoffset() is None:
        raise ValueError('pilot_cutoff_requires_timezone')
    if not owner.strip() or not product_ids or len(set(product_ids)) != len(product_ids):
        raise ValueError('pilot_requires_owner_and_distinct_product_ids')
    if not 1 <= pages <= 3 or not 1 <= max_items <= 10 or not 1 <= max_images <= 8:
        raise ValueError('pilot_capture_limits_out_of_range')
    if not 1.5 <= delay <= 60:
        raise ValueError('pilot_capture_limits_out_of_range')
    return {**plan, 'scope': {
        'policy': 'knowledge_intake_pilot_v2',
        'owner': owner.strip(),
        'cutoff': cutoff.astimezone(timezone.utc).isoformat(),
        'product_ids': list(product_ids),
        'sections_by_product': plan.get('sections_by_product', {}),
        'document_sources': document_sources or {},
        'required_routes': ['manufacturer', 'specialist', 'public_specimen'],
        'conditional_route': 'dealer_manufacturer_assets',
        'target_dimensions': [
            'text', 'design', 'front', 'back', 'same_specimen_pair', 'index',
        ],
        'request_limits': dict(pages=pages, max_items=max_items, max_images=max_images,
                               delay_seconds=delay),
    }}


def pilot_steps(plan):
    scope = plan['scope']
    steps = []

    def add(key, scope_key, route, stage, *, depends=(), detail=None):
        inputs = {'scope': scope, 'scope_key': scope_key, 'depends_on': list(depends)}
        if detail is not None:
            inputs.update(detail)
        steps.append(dict(step_key=key, scope_key=scope_key, route=route, stage=stage,
                          input_sha256=content_hash(inputs), input=inputs,
                          depends_on=list(depends)))
        return key

    products = {key: [] for key in scope['product_ids']}
    for target in plan['targets']:
        products[target['product_key']].append(target)
    indexed = []
    for product, targets in products.items():
        official = add(f'{product}:official', product, 'manufacturer', 'collect')
        specialist = add(f'{product}:specialist', product, 'specialist', 'collect')
        parsed = add(f'{product}:parse', product, 'product', 'parse',
                     depends=(official, specialist))
        captures = [add(f"{product}:specimen:{target['target_hash']}", target['target_hash'],
                        'public_specimen', 'collect', detail=target) for target in targets]
        evaluated = add(f'{product}:review_primary', product, 'product', 'review_primary',
                        depends=(parsed, *captures))
        dealer = add(f'{product}:dealer:collect', product, 'dealer_manufacturer_assets',
                     'collect', depends=(evaluated,), detail={'condition': 'no_usable_image'})
        reviewed = add(f'{product}:review', product, 'product', 'review',
                       depends=(evaluated, dealer))
        indexed.append(add(f'{product}:index', product, 'product', 'index', depends=(reviewed,)))
    seal = add('batch:seal', 'batch', 'release', 'seal', depends=indexed)
    published = add('batch:publish', 'batch', 'release', 'publish', depends=(seal,))
    add('batch:verify', 'batch', 'release', 'verify', depends=(published,))
    return steps


def preview_pilot(connection, artifact_root, args):
    if not args.product_id or not args.cutoff or not args.owner:
        raise ValueError('pilot_requires_product_id_cutoff_and_owner')
    if args.section and len(args.product_id) != 1:
        raise ValueError('exact_sections_require_one_product_selector')
    cutoff = datetime.fromisoformat(args.cutoff)
    with connection.transaction():
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        current, products = publication(connection, include_revision=True)
    selection = dict(product_ids=args.product_id, selection='stratified')
    if args.section:
        selection['sections_by_product'] = {args.product_id[0]: args.section}
    plan = plan_targets(products, artifact_root, limit=args.limit, years=args.years, **selection)
    plan = pilot_scope(plan, product_ids=args.product_id, cutoff=cutoff, owner=args.owner,
                       pages=args.pages, max_items=args.max_items, max_images=args.max_images,
                       delay=args.delay, document_sources={
                           'manufacturer': args.manufacturer_source or [],
                           'specialist': args.specialist_source or [],
                           'dealer_manufacturer_assets': args.dealer_source or [],
                       })
    return current, plan


def capture_receipt(capture):
    status = {
        'captured': 'succeeded', 'no_results': 'succeeded',
        'blocked': 'blocked', 'error': 'error',
    }[capture['status']]
    return dict(status=status, capture=capture, output_sha256=content_hash(capture))


def write_json_atomically(path, value):
    with TemporaryDirectory(dir=path.parent) as temporary:
        staged = Path(temporary) / path.name
        staged.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str))
        staged.replace(path)


def save_frozen_plan(path, plan):
    if not path.exists():
        write_json_atomically(path, plan)
    elif json.loads(path.read_text()) != plan:
        raise ValueError('frozen_plan_file_does_not_match_scope')


def validate_pilot_data_root(artifact_root, batch_id, data_root):
    base = artifact_root.resolve().parent.parent
    staging = base / batch_id / 'batch'
    if (not batch_id.startswith('knowledge-auto-intake-') or staging.resolve() != staging
            or data_root.resolve() != staging):
        raise ValueError('dedicated_pilot_data_root_required')
    return staging


def apply_schema(connection, *, staged):
    directory = ROOT / 'db/migrations'
    connection.execute((directory / '0087_knowledge_intake_queue.sql').read_text())
    if staged:
        connection.execute((directory / '0098_knowledge_intake_steps.sql').read_text())


def pilot_report(steps, attempts):
    captures = [(attempt['step_id'], (attempt['result'] or {}).get('capture', {}))
                for attempt in attempts]
    candidates = {(step_id, candidate['content_sha256']): candidate
                  for step_id, capture in captures
                  for candidate in capture.get('candidates', [])}
    image_hashes = {image['sha256'] for candidate in candidates.values()
                    for image in candidate.get('images', [])}
    return {
        'stage_status': dict(Counter(f"{step['stage']}:{step['status']}" for step in steps)),
        'route_status': dict(Counter(f"{step['route']}:{step['status']}" for step in steps)),
        'candidates': {'pending_review': len(candidates)} if candidates else {},
        'captured_unique_images': len(image_hashes),
        'attempt_records': len(attempts),
        'http_requests': sum(capture.get('http_requests', 0) for _, capture in captures),
        'meaning': 'staged acquisition ledger; all candidates await independent review',
    }


def cardhobby_lock(connection):
    locked = connection.execute(
        "SELECT pg_try_advisory_lock(hashtext('knowledge-intake-cardhobby-v1')) AS ok"
    ).fetchone()
    if not locked['ok']:
        raise ValueError('cardhobby_intake_worker_already_running')


def capture_card(source, identity):
    try:
        return source.capture(identity)
    except (ValueError, OSError, RuntimeError) as error:
        return dict(status='error', diagnostic=str(error), candidates=[], attempts=[])


def collect_pilot_specimens(queue, batch_id, root, scope, max_tasks):
    cardhobby_lock(queue.db)
    limits = scope['request_limits']
    source = CardHobbyImageSource(root, delay=limits['delay_seconds'], pages=limits['pages'],
                                 max_items=limits['max_items'], max_images=limits['max_images'],
                                 exact_search=True)
    try:
        for _ in range(max_tasks):
            task = queue.claim_step(batch_id, stages=('collect',), routes=('public_specimen',),
                                    lease_seconds=3600)
            if task is None:
                break
            capture = capture_card(source, task['input']['identity'])
            if not queue.finish_step(task['id'], task['lease_token'], capture_receipt(capture)):
                raise ValueError('step_lease_expired; captured files retained for recovery')
            print(json.dumps(dict(step_key=task['step_key'], status=capture['status'],
                                  candidates=len(capture.get('candidates', []))),
                             ensure_ascii=False), flush=True)
    finally:
        source.close()


def collect_pilot_documents(queue, batch_id, root, scope, max_tasks):
    from card_platform.knowledge_intake_documents import ProductDocumentSource

    sources = scope['document_sources']
    routes = tuple(route for route in ('manufacturer', 'specialist') if sources.get(route))
    if not routes:
        raise ValueError('no_primary_document_source_configured')
    source = ProductDocumentSource(root, delay=scope['request_limits']['delay_seconds'])
    try:
        for _ in range(max_tasks):
            task = queue.claim_step(batch_id, stages=('collect',), routes=routes)
            if task is None:
                break
            route = task['route']
            capture = source.capture(scope_key=task['scope_key'], route=route, urls=sources[route])
            if not queue.finish_step(task['id'], task['lease_token'], capture_receipt(capture)):
                raise ValueError('step_lease_expired; captured files retained for recovery')
            print(json.dumps(dict(step_key=task['step_key'], status=capture['status'],
                                  candidates=len(capture.get('candidates', []))),
                             ensure_ascii=False), flush=True)
    finally:
        source.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=[
        'preview', 'init', 'run', 'collect-specimens', 'collect-documents', 'report',
        'recover', 'review', 'export',
    ])
    parser.add_argument('--batch-id', required=True)
    parser.add_argument('--data-root', type=Path)
    parser.add_argument('--apply-schema', action='store_true')
    parser.add_argument('--limit', type=int, default=300, help='Pilot target count for init')
    parser.add_argument('--years', type=int, nargs='+', default=[2023, 2024, 2025])
    parser.add_argument('--product-id', action='append', help='Exact cloud product ID or source key')
    parser.add_argument('--section', action='append', help='Exact official section for one product')
    parser.add_argument('--manufacturer-source', action='append')
    parser.add_argument('--specialist-source', action='append')
    parser.add_argument('--dealer-source', action='append')
    parser.add_argument('--cutoff', help='Frozen ISO 8601 timestamp with timezone')
    parser.add_argument('--owner', help='Operator or service responsible for the frozen pilot')
    parser.add_argument('--max-tasks', type=int, default=10)
    parser.add_argument('--pages', type=int, default=1)
    parser.add_argument('--max-items', type=int, default=2)
    parser.add_argument('--max-images', type=int, default=4)
    parser.add_argument('--delay', type=float, default=1.5)
    parser.add_argument('--review-file', type=Path)
    parser.add_argument('--details', action='store_true')
    parser.add_argument('--step-key')
    parser.add_argument('--actor')
    parser.add_argument('--reason')
    parser.add_argument('--request-id')
    args = parser.parse_args()
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}', args.batch_id):
        parser.error('batch-id must be a plain identifier')
    if args.delay < 1.5 or not 1 <= args.max_tasks <= 500:
        parser.error('delay must be >=1.5 seconds and max-tasks between 1 and 500')
    scope_extras = (args.section or args.cutoff or args.owner or args.manufacturer_source
                    or args.specialist_source or args.dealer_source)
    if args.command not in {'init', 'preview'} and (args.product_id or scope_extras):
        parser.error('scope arguments are valid for preview and init')
    if args.command == 'init' and not args.product_id and scope_extras:
        parser.error('scoped init requires --product-id')
    if args.product_id and len(args.product_id) != 1 and (
            args.manufacturer_source or args.specialist_source or args.dealer_source):
        parser.error('document sources require one exact product selector')
    if args.command == 'recover' and not all(
            (args.step_key, args.actor, args.reason, args.request_id)):
        parser.error('recover requires --step-key, --actor, --reason and --request-id')
    if args.apply_schema and args.command != 'init':
        parser.error('--apply-schema is valid only for init')
    settings = get_settings()
    if urlsplit(settings.database_url).hostname in {None, 'localhost', '127.0.0.1', '::1'}:
        parser.error('run inside the cloud API environment; local runtime KB access is disabled')
    with psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row,
                         application_name='knowledge-intake-v1') as connection:
        queue = IntakeQueue(connection)
        if args.command == 'preview':
            current, plan = preview_pilot(connection, ScopedCardCatalog().artifact_root, args)
            print(json.dumps({'batch_id': args.batch_id, 'publication': current, 'plan': plan,
                              'step_count': len(pilot_steps(plan))}, ensure_ascii=False))
            return
        if args.command == 'init':
            if args.data_root is None:
                parser.error('--data-root is required for init')
            artifact_root = ScopedCardCatalog().artifact_root.resolve()
            data_root = args.data_root.resolve()
            if not data_root.is_relative_to(artifact_root.parent.parent):
                parser.error('batch files must stay in the cloud data namespace')
            if args.product_id:
                data_root = validate_pilot_data_root(artifact_root, args.batch_id, data_root)
                current, plan = preview_pilot(connection, artifact_root, args)
                if args.apply_schema:
                    apply_schema(connection, staged=True)
                with connection.transaction():
                    if publication(connection, include_revision=True, lock=True)[0] != current:
                        raise ValueError('cloud_baseline_changed_during_planning')
                    data_root.mkdir(parents=True, exist_ok=True)
                    queue.create_batch(args.batch_id, current, plan, data_root,
                                       materialize_targets=False)
                    queue.create_steps(args.batch_id, pilot_steps(plan))
                    save_frozen_plan(data_root / 'frozen-plan.json', dict(publication=current, **plan))
            else:
                current, products = publication(connection)
                plan = plan_targets(products, artifact_root, limit=args.limit, years=args.years)
                if publication(connection)[0] != current:
                    raise ValueError('cloud_baseline_changed_during_planning')
                if args.apply_schema:
                    apply_schema(connection, staged=False)
                data_root.mkdir(parents=True, exist_ok=True)
                queue.create_batch(args.batch_id, current, plan, data_root)
                (data_root / 'frozen-plan.json').write_text(json.dumps(
                    dict(publication=current, **plan), ensure_ascii=False, indent=2))
        batch = queue.batch(args.batch_id)
        root = Path(batch['data_root'])
        scope = batch['plan_summary'].get('scope') or {}
        is_pilot = scope.get('policy') == 'knowledge_intake_pilot_v2'
        if is_pilot:
            root = validate_pilot_data_root(ScopedCardCatalog().artifact_root, args.batch_id, root)
        if is_pilot and args.command in {'run', 'review', 'export'}:
            raise ValueError('staged_pilot_requires_stage_execution')
        if args.command == 'collect-specimens':
            if not is_pilot:
                raise ValueError('collect_specimens_requires_staged_pilot')
            collect_pilot_specimens(queue, args.batch_id, root, scope, args.max_tasks)
        if args.command == 'collect-documents':
            if not is_pilot:
                raise ValueError('collect_documents_requires_staged_pilot')
            collect_pilot_documents(queue, args.batch_id, root, scope, args.max_tasks)
        if args.command == 'recover':
            if not is_pilot:
                raise ValueError('recover_requires_staged_pilot')
            queue.recover_step(args.batch_id, args.step_key, actor=args.actor,
                               reason=args.reason, request_id=args.request_id)
        if args.command in {'run', 'review', 'export'}:
            current, _ = publication(connection)
            if current != batch['publication']:
                raise ValueError('cloud_baseline_changed; create a fresh scope, preserving this batch')
        if args.command == 'run':
            cardhobby_lock(connection)
            source = CardHobbyImageSource(root, delay=args.delay, pages=args.pages,
                                         max_items=args.max_items, max_images=args.max_images)
            try:
                for _ in range(args.max_tasks):
                    task = queue.claim(args.batch_id)
                    if task is None:
                        break
                    result = capture_card(source, task['target']['identity'])
                    if not queue.finish(task['id'], task['lease_token'], result):
                        raise ValueError('task_lease_expired; captured files retained for recovery')
                    print(json.dumps(dict(task_id=str(task['id']), status=result['status'],
                                          candidates=len(result.get('candidates', []))), ensure_ascii=False),
                          flush=True)
            finally:
                source.close()
        if args.command == 'review':
            if not args.review_file:
                parser.error('--review-file is required')
            reviews = json.loads(args.review_file.read_text())
            if not isinstance(reviews, list):
                reviews = [reviews]
            for record in reviews:
                queue.review(args.batch_id, record['candidate_id'], record['review'])
        report = queue.report(args.batch_id)
        if is_pilot:
            steps = queue.steps(args.batch_id)
            attempts = queue.step_attempts(args.batch_id)
            report.update(pilot_report(steps, attempts))
            if args.details:
                report['steps'] = steps
                report['step_attempts'] = attempts
        if args.command == 'export':
            report['export'] = export_assets(queue.accepted(args.batch_id), root, root / 'export')
            report['export']['not_a_sealed_knowledge_batch'] = True
        if args.details:
            report['candidate_details'] = queue.candidates(args.batch_id)
        report['checked_at'] = datetime.now(timezone.utc).isoformat()
        if not is_pilot or args.command != 'report':
            write_json_atomically(root / 'report.json', report)
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, psycopg.Error) as error:
        # Never print the DSN/settings/SQL parameters containing environment secrets.
        print(json.dumps({'status': 'failed', 'reason': str(error)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
