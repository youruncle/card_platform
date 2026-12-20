"""Two independent views of incompatible fixed patterns, never a positive by elimination."""
from copy import deepcopy

import pytest
from test_purchase_cost_images import evidence, field
from test_purchase_cost_recall_repair import image_correction

from card_platform.purchase_cost_images import (
    digest,
    evaluate_observation,
    observation_binding,
)
from card_platform.purchase_cost_inference import apply_inference


def texture_pair():
    card = {
        "product_name": "Chrome", "player_name": "Example Player", "card_number": "EP-7",
        "parallel_name": "Disco", "image_content_hashes": {"front": "e" * 64, "back": "f" * 64},
    }
    fields = [
        field("card_number", "No. EP-7", photo=1), field("product", "Chrome"),
        field("product", "2025 Topps Chrome", photo=1), field("player", "Example Player"),
    ]
    primary = evidence(fields, deepcopy(fields))
    primary.finish_match = "different"
    primary.finish_basis = "fixed_pattern"
    primary.finish_detail = "The target has dots around the border, the candidate has angular shards."
    match = {
        "automatic": False, "recalled": True, "conflicts": [], "missing": ["平行完整名称"],
        "reasons": ["产品一致"], "item_id": "123", "evidence_hash": "receipt",
        "item_url": "https://cardhobby.com.cn/market/item/123",
        "image_urls": ["https://images.cardhobby.com/f.jpg"],
    }
    gallery = {"source_url": match["item_url"], "primary_image_url": match["image_urls"][0],
                   "image_urls": [*match["image_urls"], "https://images.cardhobby.com/b.jpg"]}
    binding = observation_binding(
        card, "123", "receipt", list(card["image_content_hashes"].values()), ["c" * 64, "d" * 64],
    )
    binding["gallery_sha256"] = digest(gallery)
    proof = image_correction()["independent_confirmation"]
    proof["evidence_binding"] = deepcopy(binding)
    secondary = proof["observation"]
    secondary.update(texture_match="different", verdict="different", reason="Dots versus shards")
    secondary["target"]["fixed_surface_pattern"] = "Round dots in a grid"
    secondary["candidate"]["fixed_surface_pattern"] = "Irregular angular shards"
    decision = {
        "source": "purchase_multi_image", "verdict": "different", "reasons": ["fixed_texture_conflict"],
        "confidence": "0", "observations": primary.model_dump(mode="json"), "schema_repair_attempted": False,
        "evidence_binding": binding, "independent_confirmation": proof, "gallery": gallery,
    }
    return card, match, decision


def test_verified_texture_difference_excludes_only_this_pair():
    card, match, decision = texture_pair()
    result = apply_inference(card, match, decision)
    assert result["conflicts"] == ["fixed_texture_conflict"] and not result["automatic"]
    assert result["visual_inference"] == decision


@pytest.mark.asyncio
@pytest.mark.parametrize("texture,expected", [("different", True), ("unknown", False), ("same", False)])
async def test_reflective_color_unknown_does_not_veto_separately_visible_texture(texture, expected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from card_platform.config import Settings
    from card_platform.purchase_cost_images import PurchaseImageObserver

    card, match, decision = texture_pair()
    decision.update(verdict="uncertain", reasons=["fixed_finish_evidence_required"])
    proof = decision["independent_confirmation"]["observation"]
    proof.update(fixed_color_match="unknown", texture_match=texture)
    observer = PurchaseImageObserver(Settings(vision_api_key="fixture"))
    observer.verifier = SimpleNamespace(_confirm_unknown_finish=AsyncMock())
    observer.remaining = 0
    result = await observer._review_texture(card, match, [b"a", b"b"], [b"c", b"d"], decision, cached=True)
    assert (result["verdict"] == "different") == expected
    match = apply_inference(card, match, result)
    assert bool(match["conflicts"]) == expected and not match["automatic"]
    assert decision["verdict"] == "uncertain" and observer.new_observations == 0
    observer.verifier._confirm_unknown_finish.assert_not_called()


@pytest.mark.parametrize("case", [
    "color_only", "weak", "no_artwork", "unknown", "same_description", "missing_back", "serial",
    "no_number", "no_product", "sticker", "wrong_primary", "duplicate", "switched", "repair",
    "incomplete", "misbound", "reflection", "wrong_source", "weak_primary", "no_second_read",
    "front", "back", "other_player", "multiple_players", "unclear", "unreadable", "different_product",
    "multiple_units",
])
def test_ambiguous_or_unbound_pair_remains_in_the_field(case):
    card, match, decision = texture_pair()
    primary = decision["observations"]
    secondary = decision["independent_confirmation"]["observation"]
    fields = primary["candidate_fields"]
    if case == "color_only":
        secondary.update(fixed_color_match="different", texture_match="same")
    elif case == "weak":
        secondary["confidence"] = ".89"
    elif case == "no_artwork":
        secondary["target"]["artwork_subjects"] = []
    elif case == "unknown":
        secondary["target"]["fixed_surface_pattern"] = "unknown"
    elif case == "same_description":
        secondary["target"]["fixed_surface_pattern"] = secondary["candidate"]["fixed_surface_pattern"]
    elif case == "missing_back":
        primary["photos"][1]["role"] = "detail"
    elif case == "serial":
        fields.append(field("serial", "2/10").model_dump())
    elif case == "no_number":
        fields[0]["photo"] = 0
    elif case == "no_product":
        fields[:] = [f for f in fields if f["kind"] != "product"]
    elif case == "sticker":
        fields[0]["origin"] = "sticker"
    elif case == "wrong_primary":
        match["image_urls"] = [decision["gallery"]["image_urls"][1]]
    elif case == "duplicate":
        decision["evidence_binding"]["candidate_sha256"] = ["c" * 64] * 2
        decision["independent_confirmation"]["evidence_binding"] = deepcopy(decision["evidence_binding"])
    elif case == "switched":
        decision["gallery"]["image_urls"].reverse()
    elif case == "repair":
        decision["reasons"] = ["repair_dropped_identity_observation"]
    elif case == "incomplete":
        decision.update(verdict="uncertain", reasons=["fixed_finish_evidence_required"])
    elif case == "misbound":
        decision["independent_confirmation"]["evidence_binding"]["order_hash"] = "old"
    elif case == "reflection":
        primary["finish_basis"] = "reflection"
    elif case == "wrong_source":
        match["item_url"] += "1"
    elif case == "multiple_units":
        match["quantity"] = 2
    elif case == "weak_primary":
        primary["finish_detail"] = ""
    elif case == "no_second_read":
        decision["independent_confirmation"] = None
    elif case in ("front", "back"):
        primary["photos"].append({"role": case, "index": 2})
        decision["gallery"]["image_urls"].append("https://images.cardhobby.com/extra.jpg")
        binding = decision["evidence_binding"]
        binding["candidate_sha256"].append("a" * 64)
        binding["gallery_sha256"] = digest(decision["gallery"])
        decision["independent_confirmation"]["evidence_binding"] = deepcopy(binding)
    elif case in ("other_player", "multiple_players"):
        for side in ("target_fields", "candidate_fields"):
            if case == "other_player":
                primary[side].pop()
            primary[side].append(field("player", "Another Player").model_dump())
    elif case == "different_product":
        for side in ("target_fields", "candidate_fields"):
            for row in primary[side]:
                if row["kind"] == "product":
                    row.update(value="Another Product", text="Another Product")
    elif case == "unclear":
        secondary["candidate"]["fixed_surface_pattern"] = "unclear"
    elif case == "unreadable":
        secondary["target"]["fixed_surface_pattern"] = "高光下无法辨认纹理"
    result = apply_inference(card, match, decision)
    assert not result["conflicts"] and not result["automatic"]


@pytest.mark.parametrize("label", ["LOWER-LEFT", "No. top right", "#右下角"])
def test_layout_label_cannot_be_a_printed_number_conflict(label):
    obs = evidence([field("card_number", label)], [field("card_number", "No. EP-7")])
    assert evaluate_observation(obs, {}, ["a", "b"])["reasons"] == ["field_semantics_requires_reread"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cached,verdict", [(False, "different"), (True, "different"), (True, "uncertain")])
async def test_live_and_cached_texture_review_obey_budget(tmp_path, cached, verdict):
    import hashlib
    import json
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from PIL import Image

    from card_platform.config import Settings
    from card_platform.purchase_cost_archive import PurchaseArchive
    from card_platform.purchase_cost_images import ObservationPending, PurchaseImageObserver

    def photo(color):
        data = BytesIO()
        Image.new("RGB", (32, 32), color).save(data, format="PNG")
        return data.getvalue()

    targets = [photo("blue"), photo("white")]
    gallery = [photo("yellow"), photo("red")]
    card, line, decision = texture_pair()
    line["title"] = "Synthetic"
    files = {}
    for side, raw in zip(("front", "back"), targets):
        files[side] = tmp_path / side
        files[side].write_bytes(raw)
        card["image_" + side + "_url"] = side
        card["image_content_hashes"][side] = hashlib.sha256(raw).hexdigest()
    binding = observation_binding(card, line["item_id"], "receipt",
                                  list(card["image_content_hashes"].values()),
                                  [hashlib.sha256(photo).hexdigest() for photo in gallery])
    binding["gallery_sha256"] = digest(decision["gallery"])
    proof = decision.pop("independent_confirmation")
    proof["evidence_binding"] = binding
    proof["observation"]["verdict"] = verdict
    decision.update(verdict="uncertain", reasons=["fixed_finish_evidence_required"], evidence_binding=binding)
    confirmation = AsyncMock(return_value=proof)
    message = SimpleNamespace(content=json.dumps(decision["observations"]))
    model = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=message)]))
    observer = PurchaseImageObserver(Settings(vision_api_key="fixture"))
    observer.verifier.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=model)))
    observer.verifier._target_path = files.get
    observer.verifier._confirm_unknown_finish = confirmation
    observer.gallery_bytes = AsyncMock(return_value=(decision["gallery"], gallery))
    observer.archive = PurchaseArchive(tmp_path / "cache", uuid4())
    if cached:
        key = digest({"binding": binding, "model": observer.verifier.parallel_model})
        observer.archive.write("pairs", key, decision)
    observer.remaining = 0
    with pytest.raises(ObservationPending):
        await observer.observe(card, line, "receipt")
    assert not confirmation.called and not model.called
    observer.remaining = 1
    result = await observer.observe(card, line, "receipt")
    assert result["verdict"] == verdict
    replayed = apply_inference(card, line, result)
    assert bool(replayed["conflicts"]) == (verdict == "different")
    assert not replayed["automatic"]
    assert await observer.observe(card, line, "receipt") == result
    assert observer.new_observations == 1 and observer.remaining == 0
    assert model.await_count == int(not cached) and confirmation.await_count == 1
    args = confirmation.await_args.args
    assert args[0] == targets[0] and args[2][1] == gallery[0] and args[3] == binding
