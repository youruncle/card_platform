"""Build and commit owner-wide cost plans from existing, private order evidence."""
import asyncio
from collections import defaultdict
from uuid import UUID

from card_platform.config import get_settings
from card_platform.domain.card_identity import CardIdentityResolver, normalize_text
from card_platform.purchase_cost import OrderCapture, evidence_hash, order_errors, prepare_purchase_recall
from card_platform.purchase_cost_allocation import allocate, plausible_edition
from card_platform.purchase_cost_archive import PurchaseArchive, fingerprint
from card_platform.purchase_cost_catalog import product_recall_fields
from card_platform.purchase_cost_images import printed_key, small_card_number_typo
from card_platform.purchase_cost_inference import inference_key
from card_platform.purchase_cost_knowledge import load_purchase_cost_knowledge, scoped_purchase_cost_knowledge
from card_platform.purchase_cost_review_photos import ReviewPhotos
from card_platform.purchase_cost_service import FIELD_GATE_KEY, owner_lock
from card_platform.purchase_cost_shipping import apply_collect_shipping_policy
from card_platform.purchase_cost_visual import load_purchase_visual_reviews
from card_platform.repository import ConflictError


ALLOCATION_VERSION = 'global-purchase-v4'


class ReviewLines:
    """Avoid full identity scoring for unrelated products in the account-wide scan.

    A listing can also be discovered via product text, a title correction with
    a printed checklist number, or a previously bound image observation.
    The normal scorer still checks each surviving pair.
    """

    def __init__(self, lines):
        self.entries = []
        self.sources = {}
        for entry in lines:
            self.sources[str(entry[0]['id'])] = (entry[1], entry[3])
            text, numbers = product_recall_fields(entry[3])
            self.entries.append((entry, normalize_text(text), next(iter(numbers)) if len(numbers) == 1 else None))

    def for_card(self, card, recalled, observed):
        number = CardIdentityResolver().resolve(card).card_number
        number = printed_key('card_number', str(number)) if number else ''
        for entry, printed, checklist in self.entries:
            unit, line, title, _ = entry
            if (recalled(line, title) or (printed and recalled(line, printed))
                    or (number and checklist and (number == checklist or small_card_number_typo(number, checklist)))
                    or (observed and inference_key(card, line, unit['evidence_hash']) in observed)):
                yield entry


def _label(card):
    year = card.get('season_start')
    if card.get('season_end') and card['season_end'] != year:
        year = f"{year or '?'}/{card['season_end']}"
    serial = card.get('serial_total') or card.get('print_run')
    parts = (
        card.get('player_name'), year, card.get('brand_name'), card.get('product_name'),
        card.get('set_name'), card.get('insert_name'), card.get('parallel_name'),
        f"#{card['card_number']}" if card.get('card_number') else None,
        f"{card.get('serial_number') or '?'}/{serial}" if serial else None,
        '签字' if card.get('is_autograph') else None, 'Patch' if card.get('is_patch') else None,
        '物料' if card.get('is_memorabilia') else None, card.get('grade_company'),
        card.get('grade_value'), card.get('grade_cert_number'),
    )
    return ' '.join(str(part) for part in parts if part) or '未识别卡片'


async def _pool(conn, owner, service):
    """Don't silently substitute a previous account's receipts for a stale archive."""
    scope = None
    if PurchaseArchive.configured(get_settings(), owner).has_history():
        from card_platform.cardhobby_account_api import account_service

        archived = await account_service().archive_orders(conn, owner)
        if archived is None:
            return None
        orders = await apply_collect_shipping_policy(
            conn, owner, [OrderCapture.model_validate(row) for row in archived]
        )
        scope = {order.external_order_id: evidence_hash(order) for order in orders}
    units = await service.purchase_units(conn, owner, scope)
    if scope is not None:
        present = {u['capture']['external_order_id']: u['evidence_hash'] for u in units}
        if (any(scope.get(k) != digest for k, digest in present.items())
                or any(o.external_order_id not in present and not order_errors(o) for o in orders)):
            return None
    return [u for u in units if u['active'] and not u['errors'] and not u['assigned_item']
            and (u['bundle_index'] or not u['assigned_child'])]


async def _observations(conn, owner):
    rows = await conn.execute(
        """SELECT collection_item_id, fingerprint, decision FROM cardhobby_cost_visual_inference
           WHERE owner_id=%s AND (fingerprint=%s OR created_at > now()-interval '7 days')""",
        (owner, FIELD_GATE_KEY),
    )
    by_card = defaultdict(dict)
    for row in await rows.fetchall():
        by_card[row['collection_item_id']][row['fingerprint']] = row['decision']
    return by_card


async def repeat_peers(conn, owner):
    """Previously proven siblings, never a list of assignable units."""
    rows = await conn.execute(
        """SELECT a.evidence->'repeat_peers' AS peers
           FROM cardhobby_cost_assignment a
           JOIN cardhobby_purchase_unit u ON u.id=a.unit_id AND u.owner_id=a.owner_id
           JOIN cardhobby_purchase_order o ON o.id=u.order_id AND o.owner_id=a.owner_id
           WHERE a.owner_id=%s AND a.confirmation='automatic' AND a.evidence ? 'repeat_peers'
             AND u.active AND o.evidence_hash=a.evidence_hash AND o.errors='[]'::jsonb""", (owner,))
    return {key for row in await rows.fetchall() for key in row['peers']}


@scoped_purchase_cost_knowledge
async def review(conn, owner, service, *, lock=False):
    query = service.CARD_QUERY + """
        WHERE ci.owner_id=%s AND ci.deleted_at IS NULL AND ci.holding_status='held'
          AND NOT EXISTS (SELECT 1 FROM card_transaction t WHERE t.collection_item_id=ci.id)
          AND NOT EXISTS (SELECT 1 FROM cardhobby_cost_assignment a WHERE a.collection_item_id=ci.id)
        ORDER BY ci.display_id"""
    rows = await (await conn.execute(query + (' FOR UPDATE OF ci' if lock else ''), (owner,))).fetchall()
    cards = {}
    for row in rows:
        cards[str(row['id'])] = await asyncio.to_thread(service.prepare_card, row, verify_photos=True)
    units = await _pool(conn, owner, service)
    notice = ''
    if units is None:
        notice = '订单历史已失效、未完整同步或绑定账号已变化，请重新同步卡淘订单。'
    elif any(c['base_currency'] != 'CNY' for c in cards.values()):
        notice = '当前账户本位币不是人民币，暂不支持批量入账。'
    choices = {}
    if units and cards:
        lines = ReviewLines(service.prepare_lines(owner, units))
        settings = get_settings()
        photos = ReviewPhotos(PurchaseArchive.configured(settings, owner), settings.resolved_upload_dir)
        knowledge = await load_purchase_cost_knowledge(conn, cards.values())
        decisions = await _observations(conn, owner)
        for key, card in cards.items():
            # A large review must not monopolize the API event loop.
            await asyncio.sleep(0)
            item = card['id']
            observed = decisions[item]
            gate = observed.pop(FIELD_GATE_KEY, {})
            visual = (await load_purchase_visual_reviews(conn, owner, item, card)
                      if card['has_confirmed_identity'] else [])
            recalled = prepare_purchase_recall(card, knowledge)
            options, _ = service.score_units(card, item, lines.for_card(card, recalled, observed),
                                             knowledge, visual, observed, recalled)
            for option in options:
                if not plausible_edition(option):
                    continue
                source = lines.sources[option['unit_id']]
                option.update(await asyncio.to_thread(photos.bind, card, option, *source))
            if gate.get('status') == 'incomplete':
                for option in options:
                    option['automatic'] = False
                    option['missing'] = [*option['missing'], '购买候选尚未完整核验']
            choices[key] = options

    plan = allocate(cards, choices, automatic_available=not notice, repeat_peers=await repeat_peers(conn, owner))
    revision = fingerprint([ALLOCATION_VERSION, owner, cards, plan, notice])
    if not lock:
        # Hash and persist complete evidence, but keep internal model observations
        # out of the page that lists the entire account.
        for row in plan.values():
            for option in [*row['candidates'], *row.get('excluded', ())]:
                option.pop('visual_review', None)
                option.pop('repeat_key', None)
                if decision := option.get('visual_inference'):
                    option['visual_inference'] = {k: decision.get(k) for k in ('verdict', 'confidence', 'reasons')}
    result = [
        dict(item_id=key, display_id=card['display_id'], label=_label(card),
             image_front_url=card.get('image_front_url'), image_back_url=card.get('image_back_url'),
             **plan[key])
        for key, card in cards.items()
    ]
    result.sort(key=lambda r: (('high', 'review', 'unmatched').index(r['tier']),
                               not any(c['can_confirm'] for c in r['candidates'])))
    return dict(revision=revision, rows=result, automatic_available=not notice, notice=notice)


def _selected(rows, selections, limit):
    if selections is None:
        return [(row, row['candidates'][0]) for row in rows if row['tier'] == 'high'][:limit]
    index = {r['item_id']: r for r in rows}
    used, selected = set(), []
    for selection in selections:
        row = index.pop(str(selection.item_id), None)
        if not row or selection.unit_id in used:
            raise ConflictError('库存卡或订单件重复、不可用，整批未入账')
        used.add(selection.unit_id)
        option = next((c for c in row['candidates'] if c['unit_id'] == str(selection.unit_id)
                       and c['can_confirm'] and c['evidence_hash'] == selection.evidence_hash), None)
        if not option:
            raise ConflictError('订单件、版本或金额与预览不一致，整批未入账')
        selected.append((row, option))
    return selected


async def commit_review(conn, owner, service, revision, *, selections=None, limit=50):
    async with conn.transaction():
        await owner_lock(conn, owner)
        plan = await review(conn, owner, service, lock=True)
        if not plan['automatic_available']:
            raise ConflictError(plan['notice'])
        if plan['revision'] != revision:
            raise ConflictError('库存或订单已变化，整批未入账，请刷新后复核')
        selected = _selected(plan['rows'], selections, limit)
        return await _record_selected(conn, owner, service, revision, selected)


async def _record_selected(conn, owner, service, revision, selected):
    # A manual transaction may have committed while the inventory query waited
    # for its row lock. Re-read the ledger in a fresh statement after locking.
    ids = [UUID(row['item_id']) for row, _ in selected]
    if ids and await (await conn.execute(
        'SELECT 1 FROM card_transaction WHERE collection_item_id=ANY(%s) LIMIT 1', (ids,)
    )).fetchone():
        raise ConflictError('已有手工交易，整批未入账，请刷新后复核')
    automatic = 0
    for row, option in selected:
        recommended = option['unit_id'] == row['suggested_unit_id']
        automatic += int(recommended)
        snapshot = dict(option, review_revision=revision, inventory_label=row['label'],
                        suggested_unit_id=row['suggested_unit_id'], automatic=recommended,
                        allocation_version=ALLOCATION_VERSION)
        if snapshot.pop('repeat_key', None) and recommended and snapshot['repeat_count'] > 1:
            snapshot['repeat_peers'] = [c['repeat_key'] for c in row['candidates']
                                        if c['unit_id'] != option['unit_id']]
        await service.record_cost(conn, owner, UUID(row['item_id']), snapshot, recommended)
    return dict(recorded=len(selected), automatic=automatic)


async def record_repeat(conn, owner, service, item_id, candidates):
    """Use the same allocation as review, only for the current lookup's empty item."""
    fresh = {(c['unit_id'], c['evidence_hash']) for c in candidates
             if not c.get('bundle_index') and (c['automatic'] or c['missing'] == ['库存未确认平行'])}
    if not fresh or (len(fresh) == 1 and not await repeat_peers(conn, owner)):
        return None
    async with conn.transaction():
        await owner_lock(conn, owner)
        plan = await review(conn, owner, service, lock=True)
        if not plan['automatic_available']:
            return None
        row = next((r for r in plan['rows'] if r['item_id'] == str(item_id)), None)
        if not row or row['tier'] != 'high':
            return None
        option = row['candidates'][0]
        if (not option.get('repeat_count') or option['unit_id'] != row['suggested_unit_id']
                or any((o['unit_id'], o['evidence_hash']) not in fresh
                       for o in row['candidates'] if o['can_confirm'])):
            return None
        await _record_selected(conn, owner, service, plan['revision'], [(row, option)])
        return {k: v for k, v in option.items() if k != 'repeat_key'}
