"""A title can prompt a stamp reread but cannot supply either printed number."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_purchase_cost_images import evidence, field
from test_purchase_cost_recall_repair import image_correction

from card_platform.purchase_cost import score_match
from card_platform.purchase_cost_images import apply_multi_observation, digest, observation_binding


def stamp_pair(title_suffix="紫平行 25编", **changes):
    card = {
        "product_name": "Origins", "player_name": "Test Player", "card_number": "83",
        "brand_name": "Panini", "season_start": 2023, "season_end": 2024,
        "serial_number": None, "serial_total": None, "is_numbered": None, "print_run": None,
        "insert_name": None, "parallel_name": None,
        "image_content_hashes": {"front": "a" * 64, "back": "b" * 64},
    } | changes
    line = {
        "title": f"2023-24 Panini Origins Test Player {title_suffix}",
        "item_url": "https://cardhobby.com.cn/market/item/123", "item_id": "123",
        "image_urls": ["https://images.cardhobby.com/fixture-front.jpg"], "quantity": 1,
    }
    match = {**score_match(card, line), **line, "evidence_hash": "receipt"}
    gallery = {
        "source_url": line["item_url"],
        "image_urls": [*line["image_urls"], "https://images.cardhobby.com/fixture-back.jpg"],
    }
    binding = observation_binding(
        card, "123", "receipt", list(card["image_content_hashes"].values()), ["c" * 64, "d" * 64],
    )
    binding["gallery_sha256"] = digest(gallery)
    proof = image_correction()["independent_confirmation"]
    proof["evidence_binding"] = deepcopy(binding)
    proof["observation"]["confidence"] = "0.86"
    fields = [
        field("brand", "Panini", photo=1), field("player", "Test Player"),
        field("product", "Origins Basketball", photo=1),
        field("season", "2023-24", photo=1), field("card_number", "No. 83", photo=1),
    ]
    pair = evidence(fields, deepcopy(fields))
    pair.finish_basis = "fixed_pattern"
    pair.finish_detail = "The printed border and vertical stripes match on both fronts."
    stamp = {"stamp": "07/25", "clear": True, "location": "right side above name"}
    decision = {
        "source": "purchase_multi_image", "verdict": "same", "reasons": ["paired_identity_similarity"],
        "similarity_inferred": True, "confidence": "0.90", "observations": pair.model_dump(mode="json"),
        "gallery": gallery, "evidence_binding": binding, "independent_confirmation": proof,
        "stamp_review": {
            "contract": "purchase-stamp-v1", "evidence_binding": deepcopy(binding),
            "target": dict(sha256="a" * 64, **stamp), "candidate": dict(sha256="c" * 64, **stamp),
        },
    }
    return card, match, decision


@pytest.mark.parametrize("unclear", [True, False])
def test_cached_similarity_supplement_uses_independent_fronts_once(monkeypatch, unclear):
    from card_platform import purchase_cost_stamp
    from card_platform.purchase_cost_images import ObservationPending, PurchaseImageObserver

    card, line, pair = stamp_pair()
    readings = pair.pop("stamp_review")
    confirmation = pair.pop("independent_confirmation")
    calls = []

    async def blind(verifier, photo):
        calls.append(photo)
        if unclear and photo == "candidate":
            return {**readings[photo], "clear": False, "stamp": None}
        return readings[photo]

    async def confirm(target, mime, row, binding):
        assert (target, row[1], binding) == ("target", "candidate", pair["evidence_binding"])
        calls.append("confirmation")
        return confirmation

    async def check():
        observer = object.__new__(PurchaseImageObserver)
        observer.verifier = SimpleNamespace(_confirm_unknown_finish=confirm, _slots=lambda _: asyncio.Semaphore(1))
        monkeypatch.setattr(purchase_cost_stamp, "read_stamp", blind)
        args = (card, line, ["target", "own_back"], ["candidate", "listing_back"])
        observer.remaining = 0
        with pytest.raises(ObservationPending):
            await observer._supplement_pair(*args, pair, cached=True)
        observer.remaining = 1
        result = await observer._supplement_pair(*args, pair, cached=True)
        assert observer.remaining == 0
        assert await observer._supplement_pair(*args, result, cached=True) is result
        assert result["observations"] == pair["observations"] and "stamp_review" not in pair
        assert calls == ["target", "candidate"] + ([] if unclear else ["confirmation"])
        assert apply_multi_observation(card, line, result)["automatic"] is not unclear

    asyncio.run(check())


@pytest.mark.parametrize("title_suffix", ["紫平行 25编", "25编"])
def test_independent_stamps_explain_missing_inventory_number_without_editing_inventory(title_suffix):
    card, match, decision = stamp_pair(title_suffix)
    original = deepcopy((card, match, decision))
    assert not match["automatic"] and "限编" in match["missing"] and not match["conflicts"]
    result = apply_multi_observation(card, match, decision)
    assert result["automatic"] and result["match_basis"] == "corroborated"
    assert result["match_method"] == "inferred" and not result["missing"] and not result["conflicts"]
    assert result["seller_title_missing"] == match["missing"] and result["inference_warnings"]
    assert result["visual_inference"] == decision and not result.get("identity_suggestions")
    assert (card, match, decision) == original


@pytest.mark.parametrize("title_suffix", [
    "50编", "非25编", "不是25编", "25编 50编", "25编 8/25", "25编 1 of 25",
    "25编 复刻版", "25编 合售", "1 of 25", "25编 重印", "25编 盗版", "25编 8／25", "25编 8∕25",
])
def test_listing_must_describe_a_single_compatible_print_run(title_suffix):
    assert not apply_multi_observation(*stamp_pair(title_suffix))["automatic"]


@pytest.mark.parametrize("inventory", [
    {"is_numbered": False}, {"print_run": 50}, {"serial_number": 8},
    {"grade_company": "PSA"}, {"is_autograph": True}, {"is_memorabilia": True},
])
def test_blind_read_cannot_overrule_inventory(inventory):
    assert not apply_multi_observation(*stamp_pair(**inventory))["automatic"]


@pytest.mark.parametrize("side", ["target", "candidate"])
@pytest.mark.parametrize("change", [
    {"stamp": "08/25"}, {"stamp": "07/50"}, {"stamp": "1 of 25"}, {"stamp": "/25"},
    {"stamp": None}, {"clear": False}, {"location": ""}, {"sha256": "d" * 64},
    {"location": "watermark"}, {"location": "score 7/25"}, {"location": "背面"},
    {"location": "N/A"}, {"location": "卡套标号处"},
])
def test_stamp_requires_two_bound_complete_visible_fractions(side, change):
    card, match, decision = stamp_pair()
    decision["stamp_review"][side].update(change)
    assert not apply_multi_observation(card, match, decision)["automatic"]


@pytest.mark.parametrize("kind, change", [
    ("player", {"text": "Other Player"}), ("product", {"text": "Other product"}),
    ("card_number", {"text": "No. 84"}), ("brand", {"photo": 3}), ("season", {"photo": 3}),
])
def test_unbound_or_contradictory_literal(kind, change):
    card, match, decision = stamp_pair()
    next(f for f in decision["observations"]["candidate_fields"] if f["kind"] == kind).update(change)
    assert not apply_multi_observation(card, match, decision)["automatic"]


@pytest.mark.parametrize("kind,value,allowed", [
    ("serial", "08/25", False), ("serial", "07/25", True),
    ("card_number", "84", False), ("player", "Other Player", False),
])
def test_supplement_does_not_bypass_a_product_transcription(kind, value, allowed):
    from card_platform.purchase_cost_catalog import CONTRACT

    card, match, decision = stamp_pair()
    pair = decision["observations"]
    match["product_evidence"] = {
        "binding": {"item_id": match["item_id"], "item_url": match["item_url"], "contract": CONTRACT,
                    "image_hashes": decision["evidence_binding"]["candidate_sha256"]},
        "observations": {"single_card": True, "photos": pair["photos"],
                         "fields": [*pair["candidate_fields"], field(kind, value).model_dump()]},
        "cost_authorized": False,
    }
    assert apply_multi_observation(card, match, decision)["automatic"] is allowed


@pytest.mark.parametrize("change", [
    "no_review", "missing_side", "old_contract", "other_order", "other_gallery",
    "no_confirmation", "stale_confirmation", "unclear_texture", "weak_front",
    "receipt_changed", "wrong_primary", "quantity", "conflict", "other_gap",
    "missing_anchor", "back_missing", "reflection", "repaired", "sticker_number",
    "edition", "other_stamp", "season", "brand", "player", "card_number",
])
def test_paired_stamps_cannot_replace_full_binding_and_printed_identity(change):
    card, match, decision = stamp_pair()
    review = decision["stamp_review"]
    proof = decision["independent_confirmation"]
    pair = decision["observations"]
    fields = pair["candidate_fields"]
    if change == "no_review":
        del decision["stamp_review"]
    elif change == "missing_side":
        del review["candidate"]
    elif change == "old_contract":
        review["contract"] = "old"
    elif change == "other_order":
        review["evidence_binding"]["order_hash"] = "other"
    elif change == "other_gallery":
        decision["gallery"]["image_urls"].reverse()
    elif change == "no_confirmation":
        decision["independent_confirmation"] = None
    elif change == "stale_confirmation":
        proof["evidence_binding"]["item_id"] = "other"
    elif change == "unclear_texture":
        proof["observation"]["texture_match"] = "unknown"
    elif change == "weak_front":
        proof["observation"]["confidence"] = "0.5"
    elif change == "receipt_changed":
        match["evidence_hash"] = "other"
    elif change == "wrong_primary":
        match["image_urls"] = decision["gallery"]["image_urls"][1:]
    elif change == "quantity":
        match["quantity"] = 2
    elif change == "conflict":
        match["conflicts"] = ["平行颜色冲突"]
    elif change == "other_gap":
        match["missing"].append("球员")
    elif change == "missing_anchor":
        match["reasons"].remove("年份一致")
    elif change == "back_missing":
        pair["photos"][1]["role"] = "advertisement"
    elif change == "reflection":
        pair["finish_basis"] = "reflection"
    elif change == "repaired":
        decision["reasons"].append("repair_dropped_identity_observation")
    elif change == "sticker_number":
        next(f for f in fields if f["kind"] == "card_number")["origin"] = "sticker"
    elif change == "edition":
        fields.append(field("edition", "1 of 25", photo=1).model_dump())
    elif change == "other_stamp":
        fields.append(field("serial", "08/25").model_dump())
    else:
        # Both photographs may agree with one another but contradict inventory.
        value = {"season": "2022-23", "brand": "Topps", "player": "Other Player", "card_number": "84"}[change]
        for source in (pair["target_fields"], fields):
            next(f for f in source if f["kind"] == change).update(text=value, value=value)
    assert not apply_multi_observation(card, match, decision)["automatic"]
