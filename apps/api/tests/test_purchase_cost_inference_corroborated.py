"""A softer purchase decision still needs several independently bound anchors."""

from copy import deepcopy
from decimal import Decimal

import pytest

from card_platform.domain.independent_finish import independent_finish_is_current
from card_platform.purchase_cost_images import digest, observation_binding
from card_platform.purchase_cost_inference import apply_inference
from test_purchase_cost_images import evidence, field
from test_purchase_cost_recall_repair import image_correction


def numbered_pair(*, signed=False, **changes):
    card = dict(
        product_name="Prizm", player_name="Example Player", card_number="EP-7",
        serial_number=8, serial_total=75, is_numbered=True,
        is_autograph=signed, image_content_hashes={"front": "a" * 64, "back": "b" * 64},
    ) | changes
    fields = [
        field("card_number", "No. EP-7", photo=1),
        field("product", "2025-26 Panini Prizm Basketball", photo=1),
        field("player", "Example Player"),
        field("serial", "08/75"),
    ]
    if signed:
        fields.append(field("autograph", "Example Player"))
        fields[-1].text = "CERTIFIED AUTOGRAPH ISSUE"
    observed = evidence(fields, deepcopy(fields))
    gallery = {"image_urls": ["https://images.cardhobby.com/f.jpg", "https://images.cardhobby.com/b.jpg"]}
    binding = observation_binding(
        card, "123", "receipt", list(card["image_content_hashes"].values()), ["c" * 64, "d" * 64],
    )
    binding["gallery_sha256"] = digest(gallery)
    proof = image_correction()["independent_confirmation"]
    proof["evidence_binding"] = deepcopy(binding)
    proof["observation"]["confidence"] = "0.93" if signed else "0.86"
    reasons = ["paired_multi_photo_observation"]
    if not signed:
        reasons.append("independent_finish_unconfirmed")
    decision = dict(
        source="purchase_multi_image", verdict="same" if signed else "uncertain",
        confidence="0.90" if signed else "0", observations=observed.model_dump(mode="json"),
        evidence_binding=binding, independent_confirmation=proof, reasons=reasons, gallery=gallery,
    )
    match = dict(
        automatic=False, recalled=True, conflicts=[], missing=["平行完整名称"],
        reasons=["球员姓名或知识库别名一致", "产品一致", "限编一致"],
        item_id="123", evidence_hash="receipt",
    )
    return card, match, decision


@pytest.mark.parametrize("signed", [False, True])
def test_complete_serial_and_paired_printed_identity_corroborate_two_matching_fronts(signed):
    card, match, decision = numbered_pair(signed=signed)
    match["review_evidence"] = None
    original = deepcopy(decision)
    assert independent_finish_is_current(
        decision["independent_confirmation"], decision["evidence_binding"]
    ) is signed
    result = apply_inference(card, match, decision)
    assert result["automatic"] and result["match_method"] == "inferred"
    assert result["match_basis"] == "corroborated"
    assert result["seller_title_missing"] == ["平行完整名称"] and result["missing"] == []
    assert result["inference_warnings"] and any("流水" in reason for reason in result["reasons"])
    assert Decimal(result["confidence"]) <= Decimal("0.93" if signed else "0.86")
    assert decision == result["visual_inference"] == original


@pytest.mark.parametrize("changes", [
    dict(serial_number=None), dict(serial_total=None), dict(serial_number=9), dict(print_run=150),
    dict(card_number="EP-8"), dict(card_number=None), dict(product_name="Select"),
    dict(player_name="Different Player"), dict(grade_company="PSA"), dict(is_patch=True),
    dict(is_memorabilia=True), dict(is_redemption=True),
    dict(is_numbered=False),
    dict(image_content_hashes={"front": "a" * 64}),
])
def test_missing_or_contradictory_inventory_cannot_be_completed_by_similarity(changes):
    assert not apply_inference(*numbered_pair(**changes))["automatic"]


@pytest.mark.parametrize("kind", ["player", "card_number", "serial", "product", "autograph"])
def test_both_sides_of_pair_must_supply_printed_anchors(kind):
    card, match, decision = numbered_pair(signed=kind == "autograph")
    fields = decision["observations"]["candidate_fields"]
    next(row for row in fields if row["kind"] == kind)["origin"] = "sticker"
    assert not apply_inference(card, match, decision)["automatic"]


@pytest.mark.parametrize("change", [
    "different_finish", "different_artwork", "stale_proof", "stale_order", "gallery_changed",
    "missing_detail", "wrong_version", "unverified_serial", "title_conflict", "damaged_repair",
    "weak_front", "unknown_view", "wrong_signer", "only_reflection", "signed_weak_front",
    "no_signature_mark", "no_back_fields", "empty_gallery", "duplicate_side_with_ad",
])
def test_no_softening_when_the_order_or_fixed_design_is_uncertain(change):
    card, match, decision = numbered_pair(
        signed=change in {"wrong_signer", "signed_weak_front", "no_signature_mark"}
    )
    primary = decision["observations"]
    proof = decision["independent_confirmation"]
    secondary = proof["observation"]
    if change == "different_finish":
        secondary["fixed_color_match"] = "different"
    elif change == "different_artwork":
        secondary["artwork_match"] = "different"
    elif change == "stale_proof":
        proof["evidence_binding"]["target_sha256"] = ["f" * 64]
    elif change == "stale_order":
        match["evidence_hash"] = "another-receipt"
    elif change == "gallery_changed":
        decision["gallery"]["image_urls"].reverse()
    elif change == "missing_detail":
        secondary["candidate"]["artwork_subjects"] = []
    elif change == "wrong_version":
        primary["finish_match"] = "different"
    elif change == "unverified_serial":
        next(f for f in primary["candidate_fields"] if f["kind"] == "serial")["text"] = "/75"
    elif change == "title_conflict":
        match["conflicts"] = ["平行工艺冲突"]
    elif change == "damaged_repair":
        decision["reasons"].append("repair_dropped_identity_observation")
    elif change == "weak_front":
        secondary["confidence"] = "0.72"
    elif change == "unknown_view":
        primary["photos"][1]["role"] = "unknown"
    elif change == "wrong_signer":
        for key in ("target_fields", "candidate_fields"):
            next(f for f in primary[key] if f["kind"] == "autograph")["value"] = "Someone Else"
    elif change == "only_reflection":
        primary["finish_basis"] = "reflection"
    elif change == "signed_weak_front":
        secondary["confidence"] = "0.86"
    elif change == "no_signature_mark":
        next(f for f in primary["candidate_fields"] if f["kind"] == "autograph")["text"] = "Player"
    elif change == "no_back_fields":
        for row in primary["candidate_fields"]:
            row["photo"] = 0
    elif change == "empty_gallery":
        decision["gallery"]["image_urls"].clear()
        decision["evidence_binding"]["gallery_sha256"] = digest(decision["gallery"])
        proof["evidence_binding"] = deepcopy(decision["evidence_binding"])
    elif change == "duplicate_side_with_ad":
        decision["gallery"]["image_urls"].append("https://images.cardhobby.com/ad.jpg")
        primary["photos"].append({"index": 2, "role": "advertisement"})
        decision["evidence_binding"]["candidate_sha256"] = ["c" * 64, "c" * 64, "d" * 64]
        decision["evidence_binding"]["gallery_sha256"] = digest(decision["gallery"])
        proof["evidence_binding"] = deepcopy(decision["evidence_binding"])
    assert not apply_inference(card, match, decision)["automatic"]
