"""Assignment decisions are about units, not prices or row arrival order."""
from itertools import product

import pytest

from card_platform.purchase_cost_allocation import allocate, maximum_assignment


def card(index, **fields):
    return dict(display_id=index, player_name="Player", brand_name="Topps",
                product_name="Chrome", season_start=2024, card_number="1", **fields)


def unit(key, price="10.00", **fields):
    return {
        "unit_id": key, "automatic": True, "item_id": key, "order_id": key, "unit_index": 1,
        "ordered_at": "2025-01-01", "status": "已完成", "snapshot_at": "2025-01-02",
        "card_price": price, "shipping": "1.00", "order_shipping": "1.00", "currency": "CNY",
        "order_paid_total": str(float(price) + 1), "evidence_hash": "a" * 64,
        "comparison_status": "ready", "artwork_supported": True, "comparison_image_url": "front.jpg", "image_urls": ["front.jpg"],
        "reasons": ["卡号一致"], "conflicts": [], "missing": [], **fields,
    }


def test_augmenting_path_preserves_only_choice_and_ignores_page_order():
    cards = {"a": card(1, parallel_name="Gold"), "b": card(2)}
    rows = allocate(cards, {"a": [unit("1"), unit("2")], "b": [unit("1")]})
    assert [rows[k]["suggested_unit_id"] for k in cards] == ["2", "1"]
    assert rows["a"]["candidates"][0]["allocation_method"] == "global"
    assert rows["b"]["candidates"][0]["competitors"] == 1


def test_interchangeable_take_real_price_stably_and_stop_at_quantity():
    cards = {k: card(i) for i, k in enumerate("abc")}
    units = [unit("1", "40.00"), unit("2", "18.00")]
    result = allocate(cards, dict.fromkeys(cards, units))
    assert result == allocate(dict(reversed(list(cards.items()))), dict.fromkeys(cards, units[::-1]))
    assert [result[k]["suggested_unit_id"] for k in cards] == ["1", "2", None]
    assert [result[k]["candidates"][0]["card_price"] for k in "ab"] == ["40.00", "18.00"]
    assert result["b"]["candidates"][0]["allocation_method"] == "interchangeable"
    assert result["c"]["tier"] == "review"
    assert "review_tier" not in units[0]


@pytest.mark.parametrize("extra", [
    {"serial_number": 2, "serial_total": 10}, {"grade_company": "PSA"},
    {"is_autograph": True}, {"parallel_name": "Red"}, {"card_number": None},
    {"is_patch": True}, {"is_numbered": True}, {"grade_cert_number": "123"},
])
def test_distinct_or_incomplete_inventory_cannot_break_ties(extra):
    rows = allocate({"a": card(1), "b": {**card(2), **extra}}, {"a": [unit("1")], "b": [unit("1")]})
    assert all(row["tier"] == "review" for row in rows.values())


def test_cannot_infer_if_evidence_or_account_is_incomplete():
    cards = {k: card(i) for i, k in enumerate("abcdefg")}
    candidates = {
        "a": [unit("1", order_paid_total=None)], "b": [unit("2", conflicts=["版本冲突"])],
        "c": [unit("3", missing=["购买候选尚未完整核验"], automatic=False)],
        "d": [unit("4", shipping_basis="owner_default")], "e": [unit("5", snapshot_at=None)],
        "f": [unit("6", automatic=False, missing=["年份"])],
    }
    rows = allocate(cards, candidates)
    assert not any(r["tier"] == "high" for r in rows.values())
    assert rows["g"]["tier"] == "unmatched"
    assert rows["f"]["candidates"][0]["can_confirm"]
    assert not rows["b"]["candidates"][0]["can_confirm"]
    locked = allocate(cards, {"a": [unit("1")]}, automatic_available=False)
    assert not locked["a"]["candidates"][0]["can_confirm"]


def test_supports_inference_with_checklist_and_season_end_but_not_with_other_gaps():
    hint = dict(automatic=False, soft_differences=["卖家单年与库存跨年赛季写法不同"])
    rows = allocate({k: card(i) for i,k in enumerate("abc")}, {
        "a": [unit("1", **hint)], "b": [unit("2", **hint, reasons=[])],
        "c": [unit("3", **hint, missing=["限编"])],
    })
    assert rows["a"]["tier"] == "high"
    assert "赛季" in rows["a"]["reason"]
    assert rows["b"]["tier"] == rows["c"]["tier"] == "review"


def test_all_three_by_three_graphs_against_exhaustive_optima():
    # Independent oracle for alternating cycles and both kinds of free endpoint.
    for mask in range(512):
        graph = {i: [j for j in range(3) if mask & 1 << (3*i+j)] for i in range(3)}
        valid = [a for a in product(*[[None, *v] for v in graph.values()])
                 if len(set(a) - {None}) == 3 - a.count(None)]
        size = max(3 - a.count(None) for a in valid)
        best = [a for a in valid if 3 - a.count(None) == size]
        solution, forced = maximum_assignment(graph)
        assert tuple(solution.get(i) for i in graph) in best
        assert forced == {i for i, v in solution.items() if all(a[i] == v for a in best)}


def _paired_prints(season="1997", number="1", brand="Topps", **changes):
    def fields(year):
        return [{"kind": k, "value": v, "photo": 1, "origin": "printed"} for k, v in
                [("season", year), ("card_number", number), ("player", "Player"), ("brand", brand)]]
    observation = dict(target_fields=fields("1997"), candidate_fields=fields(season),
                       photos=[dict(index=1, role="back")], **changes)
    return unit("1", match_method="inferred",
                visual_inference=dict(source="purchase_multi_image", observations=observation))


def test_interchangeable_printed_edition_without_mutating_missing_season():
    cards = {k: {**card(i), "season_start": None} for i, k in enumerate("ab")}
    choices = {k: [_paired_prints()] for k in cards}
    choices["b"] = [_paired_prints(brand="Topps Chrome")]
    choices["a"].append(unit("2", automatic=False, missing=["产品", "年份"]))
    rows = allocate(cards, choices)
    assert rows["a"]["tier"] == "high" and rows["b"]["tier"] == "review"
    assert "印刷" in rows["a"]["reason"]
    assert cards["a"]["season_start"] is None
    for other in (_paired_prints("1998"), _paired_prints(number="2"), _paired_prints(brand="Other"), unit("1")):
        choices["b"] = [other]
        assert all(r["tier"] == "review" for r in allocate(cards, choices).values())


def test_infer_omitted_year_only_with_unique_season_and_full_checklist_anchors():
    cards = {k: card(i, insert_name="Bounce House") for i, k in enumerate("ab")}
    anchors = ["球员姓名或知识库别名一致", "品牌一致", "产品一致", "Insert 一致", "卡号一致"]
    omitted = unit("1", automatic=False, reasons=anchors, missing=["年份"])
    choices = dict.fromkeys(cards, [omitted])
    row = allocate(cards, choices)["a"]
    assert row["tier"] == "high" and "年份" in row["reason"]
    for extra in (dict(reasons=anchors[:-1]), dict(missing=["年份", "产品"]),
                  dict(visual_inference={"verdict": "uncertain"})):
        assert allocate(cards, dict.fromkeys(cards, [{**omitted, **extra}]))["a"]["tier"] == "review"
    cards["c"] = {**card(3, insert_name="Bounce House"), "season_start": 2025}
    assert allocate(cards, choices)["a"]["tier"] == "review"


def test_batch_product_index_keeps_subject_checklist_typo_visual_and_source_paths():
    from card_platform.knowledge import KnowledgeResolver
    from card_platform.purchase_cost import prepare_purchase_recall
    from card_platform.purchase_cost_review import ReviewLines

    inventory = {**card(0), "player_name": "Test Player", "card_number": "AB-12",
                 "notes": "https://cardhobby.com.cn/market/item/6"}
    inputs = []
    for i, (kind, value) in enumerate([("player", "Other"), ("player", "Test Player"),
                                      ("card_number", "AB-12"), ("card_number", "BA-12"),
                                      ("player", "Unknown"), ("product", "Chrome"), ("brand", "Topps")]):
        order = {"id": i, "evidence_hash": str(i)}
        line = {"item_id": str(i), "title": "Test Player" if i == 5 else "Topps",
                "item_url": f"https://cardhobby.com.cn/market/item/{i}", "image_urls": []}
        product = {"observations": {"single_card": True, "photos": [{"index": 0, "role": "front"}],
                                    "fields": [dict(photo=0, kind=kind, value=value, origin="printed")]}}
        inputs.append((order, line, line["title"].lower(), product))
    knowledge = KnowledgeResolver()
    recall = prepare_purchase_recall(inventory, knowledge)
    index = ReviewLines(inputs)
    matches = index.for_card(inventory, recall, {})
    assert [row[0]["id"] for row in matches] == [1, 2, 3, 5, 6]
    from card_platform.purchase_cost_inference import inference_key
    key = inference_key(inventory, inputs[4][1], "4")
    matches = index.for_card(inventory, recall, {key: {"verdict": "uncertain"}})
    assert [row[0]["id"] for row in matches] == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize('status', ['missing_both', 'missing_order', 'missing_stock', 'unverified', None])
def test_no_paired_comparison_means_no_manual_or_automatic_cost(status):
    option = unit('1', comparison_status=status, comparison_image_url=None)
    row = allocate({'card': card(1)}, {'card': [option]})['card']
    assert row['tier'] == 'review' and not row['suggested_unit_id']
    assert not row['candidates'][0]['can_confirm']


def test_subject_and_year_are_not_an_edition_and_visual_mismatch_vetoes_exact_titles():
    generic = unit('1', automatic=False, reasons=['球员姓名或知识库别名一致', '年份一致', '品牌一致'],
                   missing=['产品', '库存未确认 Insert'])
    different = unit('2', visual_inference={'source': 'purchase_multi_image', 'observations': {'design_match': 'different'}})
    stock = {**card(2), 'product_name': 'Black Diamond', 'grade_company': 'PSA'}
    for c in [generic, different]:
        row = allocate({'a': stock}, {'a': [c]})['a']
        assert row['tier'] == 'unmatched' and not row['candidates']
    row = allocate({'a': stock}, {'a': [generic, different, unit('3')]})['a']
    assert [c['unit_id'] for c in row['candidates']] == ['3']


def test_wrong_artwork_vetoes_even_exact_match_and_missing_proof_cannot_confirm():
    for fields in [dict(artwork_supported=False), dict(artwork_supported=None)]:
        row = allocate({'a': card(1)}, {'a': [unit('1', **fields)]})['a']
        assert not row['suggested_unit_id'] and not any(c['can_confirm'] for c in row['candidates'])
