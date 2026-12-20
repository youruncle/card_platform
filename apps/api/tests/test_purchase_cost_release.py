"""A translated release name is discovery evidence. The pictures must stand on their own."""
from copy import deepcopy

import pytest
from test_purchase_cost_images import evidence, field

from card_platform.purchase_cost import score_match
from card_platform.purchase_cost_images import digest, multi_review_eligible, observation_binding
from card_platform.purchase_cost_inference import apply_inference


def release_decision(card, line, order_hash):
    fields = [
        field("brand", "Topps Chrome"), field("player", "Example Player"),
        field("product", "Deadpool & Wolverine", photo=1),
        field("card_number", "FX-77", photo=1),
    ]
    pair = evidence(fields, deepcopy(fields))
    pair.finish_basis = "fixed_pattern"
    pair.finish_detail = "The geometric border, its position and the red printing match on both fronts."
    gallery = {"source_url": line["item_url"],
               "image_urls": [line["image_urls"][0], "https://images.cardhobby.com/fixture-back.jpg"]}
    binding = observation_binding(
        card, line["item_id"], order_hash, [card["image_content_hashes"][k] for k in ("front", "back")],
        ["c" * 64, "d" * 64],
    )
    binding["gallery_sha256"] = digest(gallery)
    return {
        "source": "purchase_multi_image", "verdict": "same", "reasons": ["paired_identity_similarity"],
        "confidence": "0.90", "observations": pair.model_dump(mode="json"),
        "gallery": gallery, "evidence_binding": binding,
    }


def release_match(extra="", **changes):
    card = {
        "product_name": "Chrome Deadpool", "brand_name": "Topps", "season_start": 2025,
        "card_number": "FX-77", "player_name": "Example Player",
        "image_content_hashes": {"front": "a" * 64, "back": "b" * 64}, **changes,
    }
    line = {
        "item_id": "123", "item_url": "https://cardhobby.com.cn/market/item/123",
        "image_urls": ["https://images.cardhobby.com/fixture-front.jpg"], "quantity": 1,
        "title": "2025 Topps Chrome Marvel Example Player 死侍与金刚狼 棱镜折 " + extra,
    }
    return card, {**score_match(card, line), **line, "evidence_hash": "receipt"}, release_decision(card, line, "receipt")


def test_release_name_can_select_a_pair_but_must_preserve_seller_conflict():
    card, match, decision = release_match()
    assert not match["automatic"] and match["conflicts"] == ["产品或子系列冲突"]
    assert multi_review_eligible(card, match)
    assert not apply_inference(card, match, None)["automatic"]
    result = apply_inference(card, match, decision)
    assert result["automatic"] and result["match_method"] == "inferred"
    assert result["match_basis"] == "corroborated" and result["seller_title_conflicts"] == match["conflicts"]
    assert not result["missing"] and not result["conflicts"]
    assert result["visual_inference"] == decision and match["conflicts"][0] in result["inference_warnings"]


@pytest.mark.parametrize("text", [
    "Sapphire", "Chrome Black", "Spider-Man", "Bowman", "2024", "Updates", "Cosmic",
    "不是死侍与金刚狼", "非 Chrome", "蓝宝石", "Topps Chrome MLB", "Panini", "其他版合售",
    "无死侍与金刚狼", "不属于死侍与金刚狼", "复刻版", "仿卡", "重印版", "蜘蛛侠", "印刷复制",
    "其他系列", "不是原版", "仅封套", "翻印", "not original",
])
def test_other_edition_or_negation_is_not_a_release_alias(text):
    assert not apply_inference(*release_match(text))["automatic"]


@pytest.mark.parametrize("change", [
    "front_swap", "stale_order", "candidate_duplicated", "removed_back", "unknown_finish",
    "reflection", "other_art", "sticker_number", "wrong_back", "omitted_product", "same_wrong_series",
    "wrong_subject", "wrong_maker", "invented_number", "inventory_no_number", "two_units",
    "other_insert", "other_sport", "grade", "serial", "repair", "weak_observation", "missing_year",
    "ambiguous_product", "missing_film", "no_chrome", "other_conflict", "unconfirmed_print",
])
def test_catalog_difference_cannot_be_erased_by_only_a_similar_design(change):
    card, match, decision = release_match()
    obs = decision["observations"]
    fields = {f["kind"]: f for f in obs["candidate_fields"]}
    if change == "front_swap":
        match["image_urls"] = decision["gallery"]["image_urls"][1:]
    elif change == "stale_order":
        match["evidence_hash"] = "new"
    elif change == "candidate_duplicated":
        decision["evidence_binding"]["candidate_sha256"] = ["c" * 64] * 2
    elif change == "removed_back":
        obs["photos"][1]["role"] = "detail"
    elif change == "unknown_finish":
        obs["finish_match"] = "unknown"
    elif change == "reflection":
        obs["finish_basis"] = "reflection"
    elif change == "other_art":
        obs["design_match"] = "different"
    elif change == "sticker_number":
        fields["card_number"]["origin"] = "sticker"
    elif change == "wrong_back":
        fields["product"]["photo"] = 0
    elif change == "omitted_product":
        obs["target_fields"].pop(2)
    elif change == "same_wrong_series":
        for side in ("target_fields", "candidate_fields"):
            obs[side][2].update(value="Marvel Chrome", text="Marvel Chrome")
    elif change == "wrong_subject":
        for side in ("target_fields", "candidate_fields"):
            obs[side][1].update(value="Other Player", text="Other Player")
    elif change == "wrong_maker":
        fields["brand"]["text"] = "Bowman Chrome"
    elif change == "invented_number":
        fields["card_number"]["text"] = "FX-79"
    elif change == "inventory_no_number":
        card, match, decision = release_match(card_number=None)
    elif change == "two_units":
        match["quantity"] = 2
    elif change == "other_insert":
        obs["candidate_fields"].append(field("insert", "Highlights").model_dump())
    elif change == "other_sport":
        match["title"] += " NBA Basketball"
    elif change == "grade":
        card, match, decision = release_match(grade_company="PSA")
    elif change == "serial":
        obs["candidate_fields"].append(field("serial", "3/5").model_dump())
    elif change == "repair":
        decision["reasons"].append("repair_dropped_identity_observation")
    elif change == "weak_observation":
        decision["verdict"] = "uncertain"
    elif change == "missing_year":
        match["reasons"].remove("年份一致")
    elif change == "ambiguous_product":
        card, match, decision = release_match(product_name="Topps Chrome Marvel")
    elif change == "missing_film":
        match["title"] = match["title"].replace("死侍与金刚狼", "漫威")
    elif change == "no_chrome":
        match["title"] = match["title"].replace("Chrome", "")
    elif change == "other_conflict":
        match["conflicts"].append("平行颜色冲突")
    elif change == "unconfirmed_print":
        fields["product"]["text"] = "MARVEL"
    assert not apply_inference(card, match, decision)["automatic"]

@pytest.mark.parametrize("year,text", [("2024", "2024"), ("2025", "2024"), ("2024", "2025")])
def test_printed_year_cannot_disagree_with_listing_year(year, text):
    card, match, decision = release_match()
    raw = field("season", year, photo=1).model_dump()
    raw["text"] = text
    decision["observations"]["candidate_fields"].append(raw)
    assert not apply_inference(card, match, decision)["automatic"]


def test_translated_caption_only_supplements_the_same_complete_printed_caption():
    card, match, decision = release_match()
    match["title"] = match["title"].replace("Example Player", "Example Player Returns 死侍归来")
    for side in ("target_fields", "candidate_fields"):
        decision["observations"][side][1]["text"] = "EXAMPLE PLAYER RETURNS"
    assert apply_inference(card, match, decision)["automatic"]
    decision["observations"]["candidate_fields"][1]["text"] = "EXAMPLE PLAYER LEAVES"
    assert not apply_inference(card, match, decision)["automatic"]
