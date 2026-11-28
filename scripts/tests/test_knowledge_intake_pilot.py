from datetime import datetime, timezone

import pytest

from card_platform.knowledge_intake_sources import search_rows, source_queries
from scripts import knowledge_intake_worker as cli


def test_freeze_policy_tracks_product_routes_and_each_card_before_review():
    plan = {
        'targets': [
            {'card_id': 'official:set:001', 'target_hash': '1' * 64, 'product_key': 'set'},
            {'card_id': 'official:set:002', 'target_hash': '2' * 64, 'product_key': 'set'},
        ],
        'selected_targets': 2,
    }
    scope = cli.pilot_scope(
        plan, product_ids=['set'], cutoff=datetime(2026, 11, 28, tzinfo=timezone.utc),
        owner='knowledge-worker', pages=2, max_items=3, max_images=4, delay=1.5,
    )
    steps = {step['step_key']: step for step in cli.pilot_steps(scope)}
    assert scope['scope']['required_routes'] == ['manufacturer', 'specialist', 'public_specimen']
    assert scope['scope']['request_limits'] == {
        'pages': 2, 'max_items': 3, 'max_images': 4, 'delay_seconds': 1.5,
    }
    specimens = [step for step in steps.values() if step['route'] == 'public_specimen']
    assert {step['input']['card_id'] for step in specimens} == {
        'official:set:001', 'official:set:002',
    }
    assert steps['set:dealer:collect']['depends_on'] == ['set:review_primary']
    assert set(steps['set:review_primary']['depends_on']) == {
        'set:parse', f"set:specimen:{'1' * 64}", f"set:specimen:{'2' * 64}",
    }
    assert steps['batch:seal']['depends_on'] == ['set:index']
    assert steps['batch:verify']['depends_on'] == ['batch:publish']
    assert cli.pilot_steps(scope) == list(steps.values())


def test_frozen_step_digest_changes_when_capture_budget_changes():
    plan = {'targets': [{'card_id': 'official:set:001', 'target_hash': '1' * 64,
                         'product_key': 'set'}], 'selected_targets': 1}
    options = dict(product_ids=['set'], cutoff=datetime(2026, 11, 28, tzinfo=timezone.utc),
                   owner='knowledge-worker', pages=1, max_items=3, max_images=4, delay=1.5)
    first = cli.pilot_steps(cli.pilot_scope(plan, **options))
    second = cli.pilot_steps(cli.pilot_scope(plan, **{**options, 'pages': 2}))
    first_specimen = next(step for step in first if step['route'] == 'public_specimen')
    second_specimen = next(step for step in second if step['route'] == 'public_specimen')
    assert first_specimen['step_key'] == second_specimen['step_key']
    assert first_specimen['input_sha256'] != second_specimen['input_sha256']


@pytest.mark.parametrize(
    ('capture_status', 'expected_status'),
    [('captured', 'succeeded'), ('no_results', 'succeeded'),
     ('blocked', 'blocked'), ('error', 'error')],
)
def test_specimen_stage_preserves_partial_candidates_and_reports_evidence(
        capture_status, expected_status):
    source_result = {
        'status': capture_status,
        'attempts': [{'query': 'real query', 'outcome': capture_status}],
        'http_requests': 1,
        'candidates': [{'content_sha256': 'a' * 64}],
    }
    output = cli.capture_receipt(source_result)
    assert output['status'] == expected_status
    assert output['capture']['status'] == capture_status
    assert output['capture']['candidates'] == source_result['candidates']
    assert output['capture']['attempts'] == source_result['attempts']
    assert len(output['output_sha256']) == 64


def test_frozen_plan_refuses_conflicting_file_without_overwriting_it(tmp_path):
    path = tmp_path / 'frozen-plan.json'
    cli.save_frozen_plan(path, {'targets': ['original']})
    cli.save_frozen_plan(path, {'targets': ['original']})
    before = path.read_bytes()
    with pytest.raises(ValueError, match='frozen_plan'):
        cli.save_frozen_plan(path, {'targets': ['different']})
    assert path.read_bytes() == before


def test_staged_report_counts_partial_candidates_across_retries():
    candidate = {'content_sha256': 'a' * 64, 'images': [{'sha256': 'b' * 64}]}
    results = [
        {'step_id': 'a', 'result': cli.capture_receipt(
            {'status': 'error', 'http_requests': 5, 'candidates': [candidate]})},
        {'step_id': 'a', 'result': cli.capture_receipt(
            {'status': 'captured', 'http_requests': 4, 'candidates': [candidate]})},
        {'step_id': 'b', 'result': None},
    ]
    report = cli.pilot_report([{'route': 'public_specimen', 'stage': 'collect',
                                'status': 'succeeded'}], results)
    assert report['http_requests'] == 9
    assert report['attempt_records'] == 3
    assert report['captured_unique_images'] == 1
    assert report['candidates'] == {'pending_review': 1}
    assert report['stage_status'] == {'collect:succeeded': 1}


def test_exact_specimen_search_tries_proven_variant_then_wider_query():
    identity = {'player_name': 'Franz Wagner', 'product_name': 'Donruss Optic',
                'season_start': 2023, 'season_end': 2024, 'card_number': '109',
                'section': 'Base Holo'}
    assert source_queries(identity, exact=True) == [
        'Franz Wagner 2023-24 Donruss Optic Holo 109',
        'Franz Wagner 2023 Donruss Optic 109',
        'Franz Wagner Donruss Optic 109',
    ]


@pytest.mark.parametrize('metadata', [{'PageIndex': 1}, {'TotalCount': 4, 'PageIndex': 1}])
def test_search_without_rows_requires_explicit_zero_count(metadata):
    with pytest.raises(ValueError, match='unconfirmed'):
        search_rows({'result': 1, 'data': {**metadata, 'List': []}})
    assert search_rows({'result': 1, 'data': {'Total': 0, 'List': []}}) == []


def test_v2_pilot_cannot_point_to_published_files_or_other_batches(tmp_path):
    artifact_root = tmp_path / 'official-checklists' / 'artifacts'
    batch = 'knowledge-auto-intake-optic-isolated'
    staging = tmp_path / batch / 'batch'
    assert cli.validate_pilot_data_root(artifact_root, batch, staging) == staging.resolve()
    for invalid in (tmp_path, artifact_root, tmp_path / 'other' / 'batch'):
        with pytest.raises(ValueError, match='dedicated_pilot'):
            cli.validate_pilot_data_root(artifact_root, batch, invalid)
