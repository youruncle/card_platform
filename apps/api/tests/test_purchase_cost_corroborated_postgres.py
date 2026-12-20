"""Exercise the ledger and audit boundary independently of the image model."""
import os

import pytest

from card_platform import purchase_cost_service
from test_purchase_cost_postgres import client as postgres_client
from test_purchase_cost_postgres import item, order, register

client = postgres_client
pytestmark = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs isolated DB")


@pytest.fixture
def inferred(monkeypatch):
    gallery_urls = ["https://images.cardhobby.com/" + n + ".jpg" for n in ("front", "back", "ad")]
    gallery = {
        "image_urls": gallery_urls, "source_url": "https://cardhobby.com.cn/market/item/900002",
    }

    def observed(card, match, decision):
        return {
            **match, "automatic": True, "match_method": "inferred", "match_basis": "corroborated",
            "confidence": "0.86", "reasons": ["正反面与限编相符"],
            "visual_inference": {
                "gallery": gallery, "evidence_binding": {"candidate_sha256": ["a" * 64] * 3},
                "observations": {"photos": [
                    {"index": 0, "role": "front"}, {"index": 1, "role": "back"},
                    {"index": 2, "role": "advertisement"},
                ]},
                "reasons": ["paired_multi_photo_observation"],
            },
            "inference_warnings": ["平行名称不完整"],
        }

    async def no_io(*args):
        return {}

    monkeypatch.setattr(purchase_cost_service, "apply_inference", observed)
    monkeypatch.setattr(purchase_cost_service.PurchaseCostService, "prepare_visual_inference", no_io)
    monkeypatch.setattr(purchase_cost_service.PurchaseCostService, "prepare_bundle_inference", no_io)
    receipt = order()
    receipt["paid_total"] = "11.00"
    receipt["lines"][0]["image_urls"] = gallery_urls[:1]
    return receipt


def resolve(client, path, receipt):
    response = client.post(path + "/search-result", json={"orders": [receipt], "complete": True})
    assert response.status_code == 200, response.text
    return response.json()


def test_corroborated_snapshot_preserves_recorded_evidence(client, inferred):
    target = item(client, register(client))
    path = f"/v1/purchase-cost/items/{target}"
    response = resolve(client, path, inferred)
    assert response["status"] == "recorded"
    audit = client.get(path + "/audit").json()
    proof = audit["evidence"]
    assert proof["match_basis"] == "corroborated" and proof["match_method"] == "inferred"
    assert proof["snapshot_at"] and proof["order_paid_total"] == "11.00"
    assert proof["title"] == inferred["lines"][0]["title"]
    assert proof["image_urls"] == [
        "https://images.cardhobby.com/front.jpg", "https://images.cardhobby.com/back.jpg",
    ]
    assert proof["reasons"] and proof["inference_warnings"]
    assert audit["confirmation"] == "automatic" and not audit["manual_override"]
    assert resolve(client, path, inferred)["status"] == "skipped"
    inferred["lines"][0]["title"] += " changed"
    assert client.post("/v1/purchase-cost/sync", json={"orders": [inferred]}).status_code == 200
    reread = client.get(path + "/audit").json()
    assert reread["source_changed"] and reread["evidence"] == proof
    assert len(client.get(f"/v1/portfolio/items/{target}/detail").json()["transactions"]) == 1


@pytest.mark.parametrize("gap", ["no_actual_payment", "no_photo", "multiple", "in_transit", "zero_manual", "wrong_photo"])
def test_corroboration_alone_does_not_authorize_missing_or_ambiguous_receipt(client, inferred, gap):
    purchase = None
    if gap == "zero_manual":
        purchase = {"transacted_at": "2025-01-01T00:00:00Z", "price": "0", "currency": "CNY"}
    target = item(client, register(client), purchase=purchase)
    path = f"/v1/purchase-cost/items/{target}"
    if gap == "no_actual_payment":
        inferred["paid_total"] = None
    elif gap == "no_photo":
        inferred["lines"][0]["image_urls"] = []
    elif gap == "wrong_photo":
        inferred["lines"][0]["image_urls"] = ["https://images.cardhobby.com/unrelated.jpg"]
    elif gap == "multiple":
        inferred["lines"][0]["quantity"] = 2
        inferred["paid_total"] = inferred["displayed_total"] = "21.00"
    elif gap == "in_transit":
        inferred["status"] = "待收货"
    assert resolve(client, path, inferred)["status"] != "recorded"
    assert client.get(path + "/audit").json() is None
    tx = client.get(f"/v1/portfolio/items/{target}/detail").json()["transactions"]
    assert len(tx) == int(purchase is not None)
