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
        if fields['artwork_supported'] is False:
            rejected, = row['excluded']
            assert '正面' in rejected['review_reason'] and not rejected['can_confirm']
        else:
            assert not row.get('excluded')


def test_inferred_photo_roles_cannot_upgrade_a_title_to_an_automatic_purchase():
    offer = unit("1", photo_inferred=True)
    row = allocate({"a": card(1)}, {"a": [offer]})["a"]
    assert row["tier"] == "review" and row["candidates"][0]["can_confirm"]
    assert not row["suggested_unit_id"]


def repeated(key, *, finish="三色折射", **fields):
    anchors = ["球员姓名或知识库别名一致", "年份一致", "品牌一致", "产品一致"]
    defaults = dict(automatic=False, reasons=anchors, missing=["库存未确认平行"],
                    title=f"2024 Topps Chrome Player Base {finish}/瑕疵见详图/123寄售/{key}")
    return unit(key, **{**defaults, **fields})


def test_repeat_listing_draw_is_stable_price_blind_and_keeps_unit_evidence():
    offers = [repeated("35", order_id="one", card_price="2.00", total_cost="3.00"),
              repeated("36", order_id="one", card_price="8.00", total_cost="9.00")]
    picked = set()
    for i in range(20):
        key = f"stock-{i}"
        row = allocate({key: card(i)}, {key: offers})[key]
        assert row["tier"] == "high" and "同款多购" in row["reason"]
        choice = row["candidates"][0]
        assert choice["allocation_method"] == "interchangeable" and choice["repeat_count"] == 2
        assert choice["match_method"] == "inferred" and choice["missing"] == ["库存未确认平行"]
        assert choice["unit_id"] == row["suggested_unit_id"]
        picked.add(choice["unit_id"])
        assert choice["total_cost"] == next(c["total_cost"] for c in offers if c["unit_id"] == choice["unit_id"])
        assert row == allocate({key: card(i)}, {key: offers[::-1]})[key]
        repriced = [{**o, "card_price": "5.00", "total_cost": "6.00"} for o in offers]
        assert allocate({key: card(i)}, {key: repriced})[key]["suggested_unit_id"] == choice["unit_id"]
    assert picked == {"35", "36"}


@pytest.mark.parametrize("change", [
    {"finish": "Ice 碎冰折射"}, {"comparison_status": "missing_order"}, {"artwork_supported": False},
    {"missing": ["库存未确认平行", "购买候选尚未完整核验"]}, {"missing": ["平行完整名称"]},
    {"soft_differences": ["年份"]}, {"order_paid_total": None}, {"bundle_index": 1},
    {"shipping_method": "sf_collect"}, {"reasons": ["产品一致"]}, {"snapshot_at": None},
    {"visual_inference": {"verdict": "different"}}, {"conflicts": ["版本冲突"]},
    {"title": "2024 Topps Chrome Player Base 三色折射/150"}, {"unit_id": "35"},
])
def test_repeat_requires_two_distinct_supported_units_of_one_edition(change):
    second = {**repeated("36"), **change} if "finish" not in change else repeated("36", **change)
    row = allocate({"a": card(1)}, {"a": [repeated("35"), second]})["a"]
    assert row["tier"] != "high"


@pytest.mark.parametrize("extra", [
    {"grade_company": "PSA"}, {"serial_number": 10}, {"serial_total": 150},
    {"is_autograph": True}, {"parallel_name": "Purple"}, {"is_memorabilia": True},
])
def test_repeat_does_not_override_a_distinct_stock_identity(extra):
    row = allocate({"a": card(1, **extra)}, {"a": [repeated("35"), repeated("36")]})["a"]
    assert row["tier"] != "high"


def test_repeat_must_not_take_the_only_unit_of_a_confirmed_finish():
    cards = {"a": card(1), "b": card(2, parallel_name="Tri Color")}
    offers = {"a": [repeated("35"), repeated("36")], "b": [unit("35")]}
    result = allocate(cards, offers)
    assert result["b"]["suggested_unit_id"] == "35"
    assert result["a"]["suggested_unit_id"] == "36"
