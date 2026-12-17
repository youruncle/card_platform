"""Bind synthetic stamp observations to the current receipt, item and locked preview."""

import asyncio
import hashlib
import os
from copy import deepcopy
from decimal import Decimal
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from test_purchase_cost_postgres import client as postgres_client
from test_purchase_cost_postgres import order, register
from test_purchase_cost_stamp import stamp_pair

from card_platform.config import get_settings
from card_platform.purchase_cost import OrderCapture
from card_platform.purchase_cost_images import PurchaseImageObserver, digest, observation_binding
from card_platform.purchase_cost_service import PurchaseCostService
from card_platform.repository import ConflictError

client = postgres_client
pytestmark = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs isolated DB")


async def observe(self, card, line, order_hash):
    _, _, decision = stamp_pair()
    gallery = {
        "source_url": line["item_url"],
        "image_urls": [line["image_urls"][0], f"https://images.cardhobby.com/{line['item_id']}-back.jpg"],
    }
    binding = observation_binding(
        card, line["item_id"], order_hash,
        [card["image_content_hashes"][k] for k in ("front", "back")],
        [hashlib.sha256(f"fixture-{url}".encode()).hexdigest() for url in gallery["image_urls"]],
    )
    binding["gallery_sha256"] = digest(gallery)
    decision.update(gallery=gallery, evidence_binding=binding)
    decision["independent_confirmation"]["evidence_binding"] = deepcopy(binding)
    review = decision["stamp_review"]
    review["evidence_binding"] = deepcopy(binding)
    for role in ("target", "candidate"):
        review[role]["sha256"] = binding[role + "_sha256"][0]
    return decision


@pytest.mark.parametrize("case", [
    "paid", "display_only", "two_matches", "no_competitor_photo", "multi_unit_competitor", "replaced_front",
])
def test_stamp_pair_requires_unique_paid_order_and_current_pictures(client, monkeypatch, case):
    monkeypatch.setattr(PurchaseImageObserver, "observe", observe)
    owner = UUID(register(client))
    card, line, _ = stamp_pair()
    response = client.post("/v1/portfolio/items", json={
        "owner_id": str(owner),
        "card": {k: card[k] for k in (
            "player_name", "brand_name", "product_name", "season_start", "season_end", "card_number",
        )},
    })
    assert response.status_code == 201, response.text
    item = UUID(response.json()["id"])
    uploads = get_settings().resolved_upload_dir
    for side in ("front", "back"):
        (uploads / f"stamp-{side}.jpg").write_bytes(f"fixture-{side}".encode())

    captures = []
    competing = case in {"two_matches", "no_competitor_photo", "multi_unit_competitor"}
    for index in range(2 if competing else 1):
        quantity = 2 if index and case == "multi_unit_competitor" else 1
        receipt = order(str(900002 + index), str(900001 + index), quantity=quantity, title=line["title"])
        receipt["source_url"] = f"https://cardhobby.com.cn/Order/detail/{900001 + index}"
        if not (index and case == "no_competitor_photo"):
            receipt["lines"][0]["image_urls"] = [f"https://images.cardhobby.com/front-{index}.jpg"]
        if case != "display_only":
            receipt["paid_total"] = receipt["displayed_total"]
        captures.append(OrderCapture.model_validate(receipt))

    async def run():
        async with await AsyncConnection.connect(os.environ["TEST_DATABASE_URL"], row_factory=dict_row) as conn:
            await conn.execute(
                "UPDATE collection_item SET image_front_url=%s,image_back_url=%s WHERE id=%s",
                ("/uploads/stamp-front.jpg", "/uploads/stamp-back.jpg", item),
            )
            service = PurchaseCostService()
            result = await service.resolve_search(conn, owner, item, captures, True, preview_only=True)
            assert not result["trace"]["commit"]["written"]
            assert await service.audit(conn, owner, item) is None
            if case in {"no_competitor_photo", "multi_unit_competitor", "display_only"}:
                assert result["status"] == "unmatched", result
                if competing:
                    assert any(i["code"] == "candidate_identity_incomplete" for i in result["verification_issues"])
                return
            assert result["status"] == ("needs_confirmation" if competing else "matched"), result
            assert len(result["candidates"]) == len(captures)
            proof = result["candidates"][0]
            assert proof["match_basis"] == "corroborated" and proof["match_method"] == "inferred"
            assert "限编" in proof["seller_title_missing"] and proof["inference_warnings"]
            assert len(proof["image_urls"]) == 2

            async def confirm():
                return await service.confirm(
                    conn, owner, item, UUID(proof["unit_id"]), proof["evidence_hash"],
                    automatic=True, order_scope={capture.external_order_id for capture in captures},
                )

            if case == "replaced_front":
                (uploads / "stamp-front.jpg").write_bytes(b"changed after preview")
            if competing or case == "replaced_front":
                with pytest.raises(ConflictError):
                    await confirm()
                assert await service.audit(conn, owner, item) is None
                return
            assert (await confirm())["status"] == "recorded"
            assert (await confirm())["status"] == "already_recorded"
            audit = await service.audit(conn, owner, item)
            assert audit["confirmation"] == "automatic" and not audit["manual_override"]
            assert (audit["current_price"], audit["current_shipping"]) == (Decimal(10), Decimal(1))
            snapshot = audit["evidence"]
            assert snapshot["snapshot_at"] and snapshot["order_paid_total"] == "11.00"
            for key in ("order_id", "title", "image_urls", "reasons", "seller_title_missing", "inference_warnings"):
                assert snapshot[key] == proof[key]
            assert snapshot["visual_inference"]["stamp_review"] == proof["visual_inference"]["stamp_review"]
            current = await service.card(conn, owner, item)
            assert current["serial_number"] is None and current["serial_total"] is None

    asyncio.run(run())
    detail = client.get(f"/v1/portfolio/items/{item}/detail").json()
    assert len(detail["transactions"]) == int(case == "paid")
