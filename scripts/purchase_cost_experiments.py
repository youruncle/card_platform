"""Offline comparison for the purchase supervisor. No database or account access.

Inputs are separate maps on the same frozen case IDs. Labels must come from
independent adjudication, not the strategy being scored. Negative controls are
specific excluded pairs. Predictions are final proposed bookings, never a
shortlist. Monetary values are integer fen, with shipping kept separate.
"""

from collections import Counter


def select_batch(ranked, finished):
    """Choose one discovery batch per hypothesis, preserving evidence priority."""
    for hypothesis, cards in ranked.items():
        if hypothesis in finished:
            continue
        batch = list(dict.fromkeys(cards))[:10]
        if len(batch) >= 5:
            return hypothesis, batch
    return None


def _validate(value):
    if value is None:
        return
    if not isinstance(value, (tuple, list)) or len(value) != 3:
        raise ValueError("expected a unit and two amounts")
    unit, price, shipping = value
    if (
        not isinstance(unit, str)
        or not unit.strip()
        or any(type(x) is not int or x < 0 for x in (price, shipping))
    ):
        raise ValueError("invalid unit or fen")


def compare(labels, baseline, proposed):
    """Return aggregate review evidence. Eligibility alone never authorizes writes."""
    if (
        not labels
        or labels.keys() != baseline.keys()
        or labels.keys() != proposed.keys()
    ):
        raise ValueError("comparison must cover exactly the same cases")
    count = Counter()
    units = set()
    known = set()
    additions_only = True
    for key, (group, expected) in labels.items():
        if group not in {"pending", "manual", "automatic", "negative"}:
            raise ValueError("unknown reference stratum")
        old, new = baseline[key], proposed[key]
        for value in (expected, old, new):
            _validate(value)
        if (
            group in {"manual", "automatic"}
            and not expected
            or group == "negative"
            and expected
        ):
            raise ValueError("inconsistent reference")
        if expected:
            if expected[0] in known:
                raise ValueError("duplicate reference unit")
            known.add(expected[0])
        count[group] += 1
        was_correct = bool(expected and old and tuple(old) == tuple(expected))
        correct = bool(expected and new and tuple(new) == tuple(expected))
        if tuple(old or ()) != tuple(new or ()):
            # Net counts can hide a new mistake offset by another correction.
            additions_only &= group == "pending" and old is None and correct
        if group == "pending":
            count["before"] += was_correct
            count["after"] += correct
            count["gained"] += correct and not was_correct
        elif group in {"manual", "automatic"}:
            count[group + "_baseline_hits"] += was_correct
            count[group + "_retained"] += was_correct and correct
        if was_correct and not correct:
            count["lost"] += 1
        if new is None:
            continue
        count["duplicates"] += new[0] in units
        units.add(new[0])
        if group == "negative":
            count["false_positive"] += 1
        elif not expected:
            count["unverified"] += 1
        else:
            count["wrong_unit"] += new[0] != expected[0]
            count["wrong_price"] += new[1] != expected[1]
            count["wrong_shipping"] += new[2] != expected[2]

    risks = (
        "wrong_unit",
        "wrong_price",
        "wrong_shipping",
        "unverified",
        "duplicates",
        "lost",
        "false_positive",
    )
    fields = (
        "pending",
        "manual",
        "automatic",
        "negative",
        "before",
        "after",
        "gained",
        "manual_retained",
        "automatic_retained",
    )
    eligible = (
        count["gained"] > 0
        and all(
            count[group]
            for group in ("manual_retained", "automatic_retained", "negative")
        )
        and not any(count[key] for key in risks)
    )
    n = count["pending"]
    # A baseline that abstains on a whole control group can never retain a hit.
    # Keep useful evidence for another blind trial without changing eligibility.
    missing_hits = [
        group for group in ("manual", "automatic") if not count[group + "_baseline_hits"]
    ]
    research_followup = (
        not eligible
        and count["gained"] > 0
        and additions_only
        and not count["duplicates"]
        and all(count[group] for group in ("manual", "automatic", "negative"))
    )
    return {
        **{key: count[key] for key in (*fields, *risks)},
        "before_rate": count["before"] / n if n else None,
        "after_rate": count["after"] / n if n else None,
        "gain_rate": (count["after"] - count["before"]) / n if n else None,
        "eligible": eligible,
        "missing_baseline_hits": missing_hits,
        "research_followup": research_followup,
    }
