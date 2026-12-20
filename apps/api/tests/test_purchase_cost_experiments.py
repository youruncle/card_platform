import pytest

from scripts.purchase_cost_experiments import compare, select_batch


def panel():
    labels = {
        "p": ("pending", ["u", 500, 15]),
        "q": ("pending", None),
        "h": ("manual", ["h", 450, 20]),
        "a": ("automatic", ["a", 100, 10]),
        "n": ("negative", None),
    }
    old = {key: value if key in {"a", "h"} else None for key, (_, value) in labels.items()}
    return labels, old, {**old, "p": ["u", 500, 15]}


def test_controls_are_separate_from_recovered_costs():
    result = compare(*panel())
    assert result["eligible"] and result["gained"] == 1
    assert result["before"] == 0 and result["after"] == 1 and result["pending"] == 2
    assert result["manual"] == result["automatic"] == result["negative"] == 1


@pytest.mark.parametrize(
    ("key", "guess", "reason"),
    [
        ("p", ["other", 500, 15], "wrong_unit"),
        ("p", ["u", 501, 15], "wrong_price"),
        ("p", ["u", 500, 0], "wrong_shipping"),
        ("q", ["u", 500, 15], "duplicates"),
        ("q", ["x", 500, 15], "unverified"),
        ("n", ["x", 500, 15], "false_positive"),
        ("a", None, "lost"),
    ],
)
def test_reject_unsafe_changes(key, guess, reason):
    labels, old, new = panel()
    new[key] = guess
    result = compare(labels, old, new)
    assert not result["eligible"] and result[reason]


def test_zero_lift_and_missing_controls_do_not_pass():
    labels, old, new = panel()
    assert not compare(labels, new, new)["eligible"]
    for k in ("n", "a", "h"):
        filtered = [{i: v for i, v in d.items() if i != k} for d in (labels, old, new)]
        assert not compare(*filtered)["eligible"]


def test_missing_predictions_or_non_integer_fen_fail_closed():
    labels, old, new = panel()
    with pytest.raises(ValueError):
        compare(labels, old, {**new, "new": None})
    with pytest.raises(ValueError):
        compare(labels, old, {**new, "p": ["u", 500.0, 15]})


def test_batch_is_repeatable_and_skips_tested_strategy_even_after_reordering():
    ranked = {"printed-v1": list("abcdefghi"), "roster-v1": list("mnopq")}
    assert select_batch(ranked, {}) == ("printed-v1", list("abcdefghi"))
    ranked["printed-v1"].reverse()
    assert select_batch(ranked, {"printed-v1": "reject"}) == ("roster-v1", list("mnopq"))
    assert select_batch(ranked, dict.fromkeys(ranked, "reject")) is None


def test_only_distinct_cards_make_a_batch():
    pool = {"small": list("abcda"), "large": list("abcdefghijka")}
    assert select_batch(pool, {}) == ("large", list("abcdefghij"))


def test_all_null_predictions_on_positive_controls_are_inconclusive():
    labels, old, new = panel()
    old["a"] = new["a"] = None
    result = compare(labels, old, new)
    assert not result["eligible"]


def test_unadjudicated_pending_cards_remain_in_denominator():
    result = compare(*panel())
    assert result["before_rate"] == 0
    assert result["after_rate"] == 0.5
    assert result["gain_rate"] == 0.5


def test_repeated_reference_unit_is_not_a_second_gain():
    labels, old, new = panel()
    labels["q"] = labels["p"]
    with pytest.raises(ValueError):
        compare(labels, old, new)


def test_missing_baseline_hits_route_gain_to_research_only():
    labels, old, new = panel()
    old["h"] = new["h"] = None
    old["q"] = new["q"] = ["unknown", 401, 3]
    result = compare(labels, old, new)
    assert not result["eligible"]
    assert result["unverified"] == 1 and result["gained"] == 1
    assert result["missing_baseline_hits"] == ["manual"]
    assert result["research_followup"]
    assert not compare(labels, old, old)["research_followup"]


def test_true_gain_with_clean_controls_goes_to_normal_validation():
    result = compare(*panel())
    assert result["eligible"] and not result["research_followup"]
    assert result["missing_baseline_hits"] == []


@pytest.mark.parametrize("key", ["h", "a", "n"])
def test_research_cannot_skip_a_control_group(key):
    filtered = [{k: v for k, v in values.items() if k != key} for values in panel()]
    assert not compare(*filtered)["research_followup"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, ["unknown", 300, 5]),
        (["unknown", 300, 5], None),
        (["unknown", 300, 5], ["other", 300, 5]),
        (["unknown", 300, 5], ["unknown", 301, 4]),
        (["u", 300, 5], ["u", 300, 5]),
    ],
)
def test_research_does_not_offset_changed_risks_with_a_gain(before, after):
    labels, old, new = panel()
    old["h"] = new["h"] = None
    old["q"], new["q"] = before, after
    result = compare(labels, old, new)
    assert result["gained"] == 1
    assert not result["research_followup"] and not result["eligible"]


def test_research_only_adds_correct_decisions_to_previously_empty_cards():
    labels, old, new = panel()
    old["h"] = new["h"] = None
    old["p"] = ["other", 500, 15]
    assert not compare(labels, old, new)["research_followup"]
    old["p"] = None
    new["a"] = None
    assert not compare(labels, old, new)["research_followup"]
    new["a"] = tuple(old["a"])
    assert compare(labels, old, new)["research_followup"]
