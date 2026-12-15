"""A seller's catalog label can trigger discovery but cannot prove identity."""
from copy import deepcopy

import pytest
from test_purchase_cost_images import field
from test_purchase_cost_inference_corroborated import numbered_pair

from card_platform.purchase_cost_catalog import CONTRACT
from card_platform.purchase_cost_images import digest
from card_platform.purchase_cost_inference import apply_inference
from card_platform.purchase_cost_service import product_evidence_needed


def catalog_pair(*, full_finish=False, **changes):
    card, match, decision = numbered_pair(
        insert_name="Highlight Reel", parallel_name="Blue", season_start=2025,
        season_end=2026, brand_name="Panini", **changes,
    )
    match.update(conflicts=["Insert 冲突"], missing=[], quantity=1,
                 item_url="https://cardhobby.com.cn/market/item/123",
                 image_urls=decision["gallery"]["image_urls"][:1])
    match["reasons"].extend(["品牌一致", "年份一致", "限编分子与总数一致", "平行一致"])
    match["review_evidence"] = {"source": "independent_product_images",
                                "core_agreement": ["产品一致", "Insert 一致"]}
    decision["gallery"]["source_url"] = match["item_url"]
    binding = decision["evidence_binding"]
    binding["gallery_sha256"] = digest(decision["gallery"])
    proof = decision["independent_confirmation"]
    proof["evidence_binding"] = deepcopy(binding)
    if full_finish:
        decision.update(verdict="same", reasons=["paired_multi_photo_observation"])
        proof["observation"].update(confidence="0.95")
    else:
        proof["observation"].update(texture_match="unknown", verdict="uncertain", confidence="0.74")
    obs = decision["observations"]
    for side in ["target_fields", "candidate_fields"]:
        obs[side].append(field("insert", "HIGHLIGHT REEL").model_dump())
    match["product_evidence"] = {
        "binding": {"contract": CONTRACT, "item_id": match["item_id"], "item_url": match["item_url"],
                        "image_hashes": list(binding["candidate_sha256"])},
        "observations": {"single_card": True, "photos": deepcopy(obs["photos"]),
                             "fields": deepcopy(obs["candidate_fields"])},
        "cost_authorized": False,
    }
    return card, match, decision


@pytest.mark.parametrize("conflict", ["Insert 冲突", "产品或子系列冲突"])
@pytest.mark.parametrize("full_finish", [True, False])
def test_bound_three_way_print_and_independent_front_can_explain_seller_label(conflict, full_finish):
    card, match, decision = catalog_pair(full_finish=full_finish)
    match["conflicts"] = [conflict]
    assert product_evidence_needed(None, card, {}, match, {})
    result = apply_inference(card, match, decision)
    assert result["automatic"] and result["match_basis"] == "corroborated"
    assert result["match_method"] == "inferred" and result["seller_title_conflicts"] == [conflict]
    assert result["conflicts"] == [] and conflict in result["inference_warnings"]
    assert result["visual_inference"] == decision
    if not full_finish:
        assert any("纹理" in text for text in result["inference_warnings"])


@pytest.mark.parametrize("change", [
    "unbound", "other_listing", "reordered", "unreadable", "serial_sticker", "serial_text",
    "other_product", "other_insert", "missing_insert", "wrong_number", "wrong_year", "wrong_name",
    "wrong_back", "no_primary", "quantity", "bundle", "conflicting_color", "stale", "repair",
    "other_finish", "no_artwork", "stale_gallery", "grade", "unconfirmed_product",
])
def test_even_full_finish_cannot_erase_unresolved_catalog_conflict(change):
    card, match, decision = catalog_pair(full_finish=True)
    record = match["product_evidence"]
    product = record["observations"]
    fields = {f["kind"]: f for f in product["fields"]}
    if change == "unbound":
        del match["product_evidence"]
    elif change == "other_listing":
        record["binding"]["item_id"] = "456"
    elif change == "reordered":
        record["binding"]["image_hashes"].reverse()
    elif change == "unreadable":
        product["fields"] = []
    elif change == "serial_sticker":
        fields["serial"]["origin"] = "sticker"
    elif change == "serial_text":
        fields["serial"]["text"] = "18/75"
    elif change == "other_product":
        fields["product"]["value"] = "Prizm Draft Picks"
    elif change == "other_insert":
        fields["insert"]["value"] = "Other Insert"
    elif change == "missing_insert":
        decision["observations"]["target_fields"].pop()
    elif change == "wrong_number":
        fields["card_number"]["value"] = "EP-8"
    elif change == "wrong_year":
        product["fields"].append(field("season", "2024-25").model_dump())
    elif change == "wrong_name":
        fields["player"]["value"] = "Other Player"
    elif change == "wrong_back":
        product["photos"][1]["role"] = "detail"
    elif change == "no_primary":
        match["image_urls"] = decision["gallery"]["image_urls"][1:]
    elif change == "quantity":
        match["quantity"] = 2
    elif change == "bundle":
        product["single_card"] = False
    elif change == "conflicting_color":
        match["conflicts"].append("平行颜色冲突")
    elif change == "stale":
        match["evidence_hash"] = "another"
    elif change == "repair":
        decision["reasons"].append("repair_dropped_identity_observation")
    elif change == "other_finish":
        decision["independent_confirmation"]["observation"]["texture_match"] = "different"
    elif change == "no_artwork":
        decision["independent_confirmation"]["observation"]["candidate"]["artwork_subjects"] = []
    elif change == "stale_gallery":
        decision["gallery"]["image_urls"].reverse()
    elif change == "grade":
        product["fields"].append(field("grade", "10").model_dump())
    elif change == "unconfirmed_product":
        match["review_evidence"]["core_agreement"] = ["Insert 一致"]
    assert not apply_inference(card, match, decision)["automatic"]


@pytest.mark.parametrize("reason", ["品牌一致", "年份一致", "限编分子与总数一致", "球员姓名或知识库别名一致"])
def test_incomplete_title_anchors_cannot_request_speculative_product_lookup(reason):
    card, match, _ = catalog_pair()
    match["reasons"].remove(reason)
    assert not product_evidence_needed(None, card, {}, match, {})


@pytest.mark.parametrize("change", ["color", "artwork", "negative", "weak_primary", "unclear_parallel"])
def test_texture_alone_may_be_unknown_only_with_all_other_front_anchors(change):
    card, match, decision = catalog_pair()
    front = decision["independent_confirmation"]["observation"]
    if change == "color":
        front["fixed_color_match"] = "unknown"
    elif change == "artwork":
        front["artwork_match"] = "unknown"
    elif change == "negative":
        front["verdict"] = "different"
    elif change == "weak_primary":
        decision["observations"]["finish_basis"] = "reflection"
    elif change == "unclear_parallel":
        match["reasons"].remove("平行一致")
    assert not apply_inference(card, match, decision)["automatic"]


@pytest.mark.parametrize("change", [
    "grade_label", "edition", "number_text", "embedded_season", "wrong_year", "confidence",
    "unrelated_brand", "wrong_subject_text", "mixed_season", "wrong_variant",
])
def test_raw_evidence_vetoes_alignment_of_normalized_values(change):
    card, match, decision = catalog_pair()
    fields = match["product_evidence"]["observations"]["fields"]
    pair = decision["observations"]
    if change == "grade_label":
        fields.append(field("grade_cert", "11223344", origin="grading_label").model_dump())
    elif change == "edition":
        fields.append(field("edition", "25").model_dump())
    elif change == "number_text":
        next(f for f in fields if f["kind"] == "card_number")["text"] = "No. EP-9"
    elif change in {"embedded_season", "wrong_year", "mixed_season"}:
        season = {"embedded_season": "2024-25", "wrong_year": "2024", "mixed_season": "2025-26 2023"}[change]
        for source in (fields, pair["target_fields"], pair["candidate_fields"]):
            next(f for f in source if f["kind"] == "product").update(
                text=f"{season} Panini Prizm Basketball", value=f"{season} Panini Prizm Basketball")
    elif change == "confidence":
        decision["independent_confirmation"]["observation"]["confidence"] = "0"
    elif change == "unrelated_brand":
        fields.append(field("brand", "Topps").model_dump())
    elif change == "wrong_subject_text":
        next(f for f in fields if f["kind"] == "player")["text"] = "Other Player"
    elif change == "wrong_variant":
        fields.append(field("parallel", "Red").model_dump())
    assert not apply_inference(card, match, decision)["automatic"]


@pytest.mark.parametrize("kind,value,literal", [
    ("edition", "75", "25"), ("season", "2025-26", "2024-25"),
    ("parallel", "Blue", "Red"), ("brand", "Panini", "Topps"),
])
def test_contradictory_transcription_not_overridden_by_normalization(kind, value, literal):
    card, match, decision = catalog_pair()
    raw = field(kind, value).model_dump()
    raw["text"] = literal
    match["product_evidence"]["observations"]["fields"].append(raw)
    assert not apply_inference(card, match, decision)["automatic"]


def test_season_may_come_from_the_imprint():
    card, match, decision = catalog_pair()
    raw = field("season", "2025-26", photo=1).model_dump()
    raw["text"] = "2025-26 Panini Prizm Basketball"
    match["product_evidence"]["observations"]["fields"].append(raw)
    assert apply_inference(card, match, decision)["automatic"]
