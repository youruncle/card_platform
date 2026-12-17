"""Counterexamples for excluding an unresolved item by a bound printed number."""

import pytest

from card_platform.purchase_cost_images import digest, observation_binding
from card_platform.purchase_cost_rival import different_back_number


def pair():
    card = {
        "player_name": "Test Person",
        "card_number": "AB-17",
        "image_content_hashes": {"front": "1" * 64, "back": "2" * 64},
    }
    urls = ["https://images.cardhobby.com/fixture.jpg", "https://images.cardhobby.com/b.jpg"]
    line = {
        "item_id": "912345",
        "item_url": "https://cardhobby.com.cn/market/item/912345",
        "image_urls": urls[:1],
        "evidence_hash": "receipt",
        "conflicts": [],
        "automatic": False,
    }
    gallery = {"source_url": line["item_url"], "image_urls": urls}
    binding = observation_binding(
        card, line["item_id"], "receipt", ["1" * 64, "2" * 64], ["3" * 64, "4" * 64]
    )
    binding["gallery_sha256"] = digest(gallery)

    def number(value):
        return {
            "kind": "card_number",
            "text": value,
            "value": value,
            "origin": "printed",
            "photo": 1,
        }

    obs = {
        "photos": [{"index": 0, "role": "front"}, {"index": 1, "role": "back"}],
        "target_fields": [number("AB-17")],
        "candidate_fields": [number("AB-43")],
        "front_back_consistent": True,
        "design_match": "different",
        "roster_match": True,
    }
    proof = {
        "source": "purchase_multi_image",
        "verdict": "different",
        "reasons": ["printed_card_number_conflict"],
        "observations": obs,
        "evidence_binding": binding,
        "gallery": gallery,
    }
    return card, line, proof


def test_bound_competitor_can_only_prove_a_back_number_difference():
    card, line, proof = pair()
    proof["observations"]["target_fields"][0]["text"] = "No. AB-17"
    assert different_back_number(card, line, proof)


@pytest.mark.parametrize(
    "issue",
    [
        "same",
        "unknown",
        "raw",
        "target",
        "fraction",
        "photo",
        "sticker",
        "prefix",
        "leading",
        "wrong_back",
        "extra",
        "duplicate",
        "receipt",
        "image",
        "source",
        "url",
        "role",
        "grade",
        "serial",
        "repair",
        "face",
        "hash",
        "detached",
        "changed_identity",
        "target_literal",
        "shared_image",
        "primary_ad",
        "fraction_wide",
        "date",
    ],
)
def test_ambiguous_competitor_cannot_erase_a_gate(issue):
    card, line, proof = pair()
    obs = proof["observations"]
    field = obs["candidate_fields"][0]
    binding = proof["evidence_binding"]
    if issue in {"same", "unknown"}:
        proof["verdict"] = issue
    elif issue == "raw":
        field["text"] = "AB-17"
    elif issue == "target":
        obs["target_fields"][0].update(value="AB-23", text="AB-23")
    elif issue == "target_literal":
        obs["target_fields"][0]["text"] = "AB-23"
    elif issue in {"fraction", "prefix", "leading"}:
        value = {"fraction": "43/50", "prefix": "17", "leading": "AB-017"}[issue]
        field.update(text=value, value=value)
    elif issue == "photo":
        field["photo"] = 0
    elif issue == "sticker":
        field["origin"] = "sticker"
    elif issue == "wrong_back":
        obs["front_back_consistent"] = False
    elif issue == "extra":
        obs["candidate_fields"].append(dict(field, text="AB-18", value="AB-18"))
    elif issue == "duplicate":
        binding["candidate_sha256"][1] = binding["candidate_sha256"][0]
    elif issue == "receipt":
        line["evidence_hash"] = "different"
    elif issue == "image":
        card["image_content_hashes"]["back"] = "8" * 64
    elif issue == "source":
        line["item_url"] += "5"
    elif issue == "url":
        line["image_urls"] = ["https://images.cardhobby.com/wrong.jpg"]
    elif issue == "role":
        obs["photos"][1]["role"] = "advertisement"
    elif issue == "grade":
        field["origin"] = "grading_label"
    elif issue == "serial":
        proof["reasons"] = ["serial_conflict"]
    elif issue == "repair":
        proof["schema_repair_attempted"] = True
    elif issue == "face":
        obs["photos"][0]["role"] = "back"
    elif issue == "hash":
        binding["gallery_sha256"] = "0" * 64
    elif issue == "detached":
        proof.pop("gallery")
    elif issue == "changed_identity":
        card["card_number"] = "AB-15"
    elif issue == "shared_image":
        binding["candidate_sha256"][1] = binding["target_sha256"][1]
    elif issue == "primary_ad":
        obs["photos"].append({"index": 2, "role": "advertisement"})
        proof["gallery"]["image_urls"].append("https://images.cardhobby.com/ad.jpg")
        line["image_urls"] = proof["gallery"]["image_urls"][-1:]
        binding["candidate_sha256"].append("7" * 64)
        binding["gallery_sha256"] = digest(proof["gallery"])
    elif issue == "fraction_wide":
        field.update(value="43／50", text="43／50")
    elif issue == "date":
        field.update(value="11-23-25", text="11-23-25")
    assert not different_back_number(card, line, proof)
