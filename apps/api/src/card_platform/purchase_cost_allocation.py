"""One-to-one purchase allocation for one owner, independent of display pagination."""
from collections import defaultdict, deque

from card_platform.domain.sketch_identity import is_sketch_card


def _augment(root, graph, chosen, owner):
    """Find a shortest augmenting path. Use a free unit before moving a prior choice."""
    queue = deque([root])
    previous = {root: None}
    while queue:
        card = queue.popleft()
        for unit in graph[card]:
            if unit not in owner:
                while card is not None:
                    old = chosen.get(card)
                    chosen[card] = unit
                    owner[unit] = card
                    card, unit = previous[card], old
                return
            other = owner[unit]
            if other not in previous:
                previous[other] = card
                queue.append(other)


def _reachable(graph, start):
    seen = set(start)
    queue = list(seen)
    while queue:
        for other in graph[queue.pop()]:
            if other not in seen:
                seen.add(other)
                queue.append(other)
    return seen


def _cycles(graph, reverse):
    """Iterative Kosaraju on inventory nodes. A cycle permits a rotation of units."""
    seen, order = set(), []
    for root in graph:
        if root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(graph[root]))]
        while stack:
            node, edges = stack[-1]
            other = next(edges, None)
            if other is None:
                order.append(node)
                stack.pop()
            elif other not in seen:
                seen.add(other)
                stack.append((other, iter(graph[other])))
    while order:
        root = order.pop()
        if root not in seen:
            continue
        component = {root}
        seen.remove(root)
        stack = [root]
        while stack:
            for other in reverse[stack.pop()]:
                if other in seen:
                    seen.remove(other)
                    component.add(other)
                    stack.append(other)
        if len(component) > 1:
            yield from component


def maximum_assignment(graph):
    """Return a maximum matching and cards assigned the same unit in *every* optimum."""
    chosen, owner = {}, {}
    for card in graph:
        _augment(card, graph, chosen, owner)

    # Contract matched edges. Each arrow means "can take the other card's unit".
    # Alternative maximum matchings differ by cycles or paths touching a free end.
    moves = {k: [] for k in graph}
    reverse = {k: [] for k in graph}
    spare = set()
    for card, units in graph.items():
        for unit in units:
            if unit not in owner:
                spare.add(card)
            elif owner[unit] != card:
                moves[card].append(owner[unit])
                reverse[owner[unit]].append(card)
    flexible = _reachable(moves, graph.keys() - chosen.keys()) | _reachable(reverse, spare)
    flexible.update(_cycles(moves, reverse))
    return chosen, chosen.keys() - flexible


def _printed_edition(card, candidate):
    """Compare print on both faces of a validated pair. Never set a catalogue year from ©."""
    from card_platform.purchase_cost_images import printed_key

    decision = candidate.get('visual_inference') or {}
    if candidate.get('match_method') != 'inferred' or decision.get('source') != 'purchase_multi_image':
        return None
    observation = decision.get('observations') or {}
    photos = {p['index'] for p in observation.get('photos', ())
              if p['role'] in ('front', 'back', 'detail')}

    def anchors(side):
        fields = defaultdict(set)
        for field in observation.get(side, ()):
            if field['origin'] == 'printed' and (side == 'target_fields' or field['photo'] in photos):
                fields[field['kind']].add(printed_key(field['kind'], field['value']))
        return tuple(next(iter(fields[k])) if len(fields[k]) == 1 else None
                     for k in ('season', 'card_number', 'player', 'brand'))

    target = anchors('target_fields')
    # A printed logo can include the product. Accept exactly those two readings
    # of the inventory brand, never a substring of another maker's name.
    brand = str(card.get('brand_name') or '')
    brands = {printed_key('brand', brand + suffix) for suffix in ('', str(card.get('product_name') or ''))}
    if (all(target) and target == anchors('candidate_fields')
            and target[3] in brands
            and target[1] == printed_key('card_number', str(card.get('card_number')))
            and target[0].isdigit() and len(target[0]) in (4, 8)):
        return target[:3]
    return None


def _ordinary_identity(card, options):
    required = ('player_name', 'brand_name', 'product_name', 'card_number')
    distinct = ('serial_number', 'serial_total', 'is_numbered', 'print_run', 'grade_company',
                'grade_cert_number', 'grade_value', 'condition_note', 'is_patch', 'is_memorabilia',
                'is_autograph', 'has_inscription', 'inscription_text', 'is_redemption')
    if any(not card.get(k) for k in required) or any(card.get(k) for k in distinct):
        return None
    fields = (*required, 'season_end', 'set_name', 'insert_name', 'parallel_name', 'is_rookie')
    # Preserve punctuation in checklist numbers and variants.
    identity = tuple(str(card.get(k) or '').casefold().strip() for k in fields)
    if is_sketch_card(' '.join(identity)):
        return None
    year = card.get('season_start')
    if not year:
        editions = {_printed_edition(card, option) for option in options}
        if None in editions or len(editions) != 1:
            return None
        year = editions.pop()
    return (*identity, year)


def _interchangeable(cards, graph, choices):
    """Only allow arbitrary choices within a homogeneous ordinary-card component."""
    rivals = defaultdict(set)
    for card, units in graph.items():
        for unit in units:
            rivals[unit].add(card)
    todo = {card for card in graph if graph[card]}
    while todo:
        root = todo.pop()
        component, queue = {root}, [root]
        while queue:
            for unit in graph[queue.pop()]:
                for other in rivals.pop(unit, ()):
                    if other in todo:
                        todo.remove(other)
                        component.add(other)
                        queue.append(other)
        identities = set()
        for k in component:
            eligible = set(graph[k])
            options = (c for c in choices[k] if c['unit_id'] in eligible)
            identities.add(_ordinary_identity(cards[k], options))
        if None not in identities and len(identities) == 1:
            yield from component


def _checklist(card):
    return tuple(str(card.get(k) or '').strip().casefold()
                 for k in ('player_name', 'brand_name', 'product_name', 'card_number'))


def plausible_edition(candidate):
    """Subject recall by itself is not an actionable order. Reject explicit artwork differences."""
    decision = candidate.get('visual_inference') or {}
    observed = decision.get('observations') or {}
    if (decision.get('verdict') == 'different' or observed.get('design_match') == 'different'
            or (observed.get('finish_match') == 'different' and observed.get('finish_basis') != 'reflection')):
        return False
    if '产品' not in candidate.get('missing', ()):
        return True
    anchors = {'卡号一致', '限编分子与总数一致', 'Insert 一致', '库存来源链接与商品编号一致'}
    return bool(anchors.intersection(candidate.get('reasons', ()))
                or (observed.get('design_match') == 'same' and observed.get('roster_match')
                    and observed.get('front_back_consistent')))


_PHOTO_GAPS = {
    'missing_stock': '缺少可核对的库存正面图',
    'missing_order': '缺少可核对的订单正面图',
    'missing_both': '缺少库存和订单正面图',
    'unverified': '无法确认哪张是订单卡牌正面',
}


def _eligibility(candidate, available, card, seasons):
    if not available:
        return False, False, '当前订单范围未核实'
    if candidate.get('conflicts') or candidate.get('currency') != 'CNY' or not candidate.get('evidence_hash'):
        return False, False, '身份冲突或订单凭证不完整'
    status = candidate.get('comparison_status')
    front = candidate.get('comparison_image_url')
    if status != 'ready' or not front or front not in candidate.get('image_urls', ()):
        return False, False, _PHOTO_GAPS.get(status, '缺少可核对的正面图')
    if any(candidate.get(field) is None for field in ('snapshot_at', 'card_price', 'shipping', 'order_shipping')):
        return False, False, '订单快照或费用不完整'
    if candidate.get('status') not in ('已完成', '完成') or candidate.get('order_paid_total') is None:
        return True, False, '请核对订单状态和实付金额'
    if candidate.get('shipping_basis', 'order') != 'order' or candidate.get('shipping_method', 'prepaid') != 'prepaid':
        return True, False, '请核对到付运费分摊'
    missing = candidate.get('missing', [])
    if '购买候选尚未完整核验' in missing:
        return True, False, '购买候选尚未完整核验'
    if candidate.get('automatic'):
        inferred = candidate.get('match_method') == 'inferred' or candidate.get('match_basis') == 'corroborated'
        return True, True, '图片和核心信息支持同款推断' if inferred else '同款证据通过核验'
    # Year-label variation is safe only with an actual checklist anchor and no other gap.
    if (not missing and not candidate.get('visual_inference') and '卡号一致' in candidate.get('reasons', [])
            and candidate.get('soft_differences') in (['卖家单年与库存跨年赛季写法不同'],
                                                       ['卖家跨年赛季与库存单年写法不同'])):
        return True, True, '卡号与核心信息一致，按赛季结束年份推断'
    if (missing == ['年份'] and not candidate.get('soft_differences')
            and not candidate.get('visual_inference') and not candidate.get('review_evidence')
            and card.get('insert_name') and _ordinary_identity(card, ())
            and len(seasons) == 1 and {'球员姓名或知识库别名一致', '品牌一致', '产品一致',
                                      'Insert 一致', '卡号一致'} <= set(candidate['reasons'])):
        return True, True, '标题缺年份，球员、品牌、产品、特卡及卡号一致，待补库存仅一个赛季'
    return True, False, '正面图案相近，需核对' + '、'.join(missing or ['卡片版本或商品图'])


def _unit_key(c):
    return (c.get('ordered_at', ''), c['order_id'], c['item_id'], c['unit_index'],
            c.get('bundle_index', 0), c['unit_id'])


def allocate(cards: dict[str, dict], candidates: dict[str, list[dict]], *, automatic_available=True):
    graph, choices = {}, {}
    claims = defaultdict(set)
    seasons = defaultdict(set)
    for card in cards.values():
        seasons[_checklist(card)].add((card.get('season_start'), card.get('season_end')))
    for key in sorted(cards, key=lambda k: (cards[k].get('display_id', 0), k)):
        graph[key], choices[key] = [], []
        for candidate in sorted(candidates.get(key, ()), key=_unit_key):
            if not plausible_edition(candidate):
                continue
            if candidate.get('comparison_status') == 'ready' and candidate.get('artwork_supported') is not True:
                continue
            unit = candidate['unit_id']
            allowed, high, why = _eligibility(candidate, automatic_available, cards[key],
                                               seasons[_checklist(cards[key])])
            claims[unit].add(key)
            choices[key].append(dict(candidate, can_confirm=allowed, review_reason=why,
                                     review_tier='review', allocation_method='manual'))
            if high:
                graph[key].append(unit)
                if not candidate.get('automatic'):
                    choices[key][-1].update(match_method='inferred', inference_warnings=[why])
    chosen, forced = maximum_assignment(graph)
    interchangeable = set(_interchangeable(cards, graph, choices))
    result = {}
    for key, options in choices.items():
        suggestion = None
        eligible = set(graph[key])
        for option in options:
            unit = option['unit_id']
            option['competitors'] = len(claims[unit]) - 1
            option['automatic'] = False
            if unit not in eligible:
                continue
            if chosen.get(key) == unit and (key in forced or key in interchangeable):
                if key not in forced:
                    method, reason = 'interchangeable', '普通同款按库存和订单顺序分配，取实际单件价'
                    if not cards[key].get('season_start'):
                        reason = '双方卡图印刷年份和卡号一致，' + reason
                elif option['competitors'] or len(eligible) > 1:
                    method, reason = 'global', '全局分配后归属唯一'
                else:
                    method, reason = 'unique', '唯一高置信订单件'
                suggestion = unit
                option.update(automatic=True, review_tier='high', allocation_method=method,
                              review_reason=f"{option['review_reason']}，{reason}")
            elif key not in chosen:
                option['review_reason'] = '可用订单件不足，需核对归属'
            else:
                option['review_reason'] = '存在多种分配，需核对实物或版本'
        options.sort(key=lambda c: (c['unit_id'] != suggestion, not c['can_confirm'],
                                    c['unit_id'] not in eligible, -float(c.get('confidence', 0))))
        no_match = ('已排除版式冲突或缺少同款依据的订单' if candidates.get(key) else '暂无可用的同款订单件')
        result[key] = dict(tier='high' if suggestion else 'review' if options else 'unmatched',
                           reason=options[0]['review_reason'] if options else no_match,
                           suggested_unit_id=suggestion, candidates=options)
    return result
