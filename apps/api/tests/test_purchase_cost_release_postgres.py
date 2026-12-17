"""Licensed release evidence must survive the live preview and locked ledger checks."""

import asyncio
import os
from decimal import Decimal
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from test_purchase_cost_postgres import client as postgres_client
from test_purchase_cost_postgres import order, register
from test_purchase_cost_release import release_decision

from card_platform.config import get_settings
from card_platform.purchase_cost import OrderCapture
from card_platform.purchase_cost_images import PurchaseImageObserver
from card_platform.purchase_cost_service import PurchaseCostService
from card_platform.repository import ConflictError

client = postgres_client
pytestmark = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs isolated DB")


@pytest.mark.parametrize("case", [
    "paid", "display_only", "in_transit", "two_matches", "wrong_gallery", "replaced_back",
    "no_competitor_photo", "multi_unit_competitor",
])
def test_release_order_requires_bound_preview_and_locked_recheck(client, monkeypatch, case):
    owner = UUID(register(client))
    response = client.post("/v1/portfolio/items", json={
        "owner_id": str(owner),
        "card": {
            "player_name": "Example Player", "brand_name": "Topps", "season_start": 2025,
            "product_name": "Chrome Deadpool", "card_number": "FX-77",
        },
    })
    assert response.status_code == 201, response.text
    item = UUID(response.json()["id"])
    uploads = get_settings().resolved_upload_dir
    for side in ("front", "back"):
        (uploads / f"release-{side}.jpg").write_bytes(f"fixture-{side}".encode())

    captures = []
    competing = case in {"two_matches", "no_competitor_photo", "multi_unit_competitor"}
    for index in range(2 if competing else 1):
        receipt = order(str(900002 + index), str(900001 + index),
                        quantity=2 if index and case == "multi_unit_competitor" else 1,
                        title="2025 Topps Chrome Marvel Example Player 死侍与金刚狼 棱镜折")
        receipt["source_url"] = f"https://cardhobby.com.cn/Order/detail/{900001 + index}"
        receipt["lines"][0]["image_urls"] = [f"https://images.cardhobby.com/front-{index}.jpg"]
        if index and case == "no_competitor_photo":
            receipt["lines"][0]["image_urls"] = []
        if case != "display_only":
            receipt["paid_total"] = receipt["displayed_total"]
        if case == "in_transit":
            receipt["status"] = "待收货"
        captures.append(OrderCapture.model_validate(receipt))

    async def observe(self, card, line, order_hash):
        if case == "wrong_gallery":
            line = {**line, "image_urls": ["https://images.cardhobby.com/another-item.jpg"]}
        return release_decision(card, line, order_hash)

    monkeypatch.setattr(PurchaseImageObserver, "observe", observe)

    async def run():
        async with await AsyncConnection.connect(
            os.environ["TEST_DATABASE_URL"], row_factory=dict_row,
        ) as conn:
            await conn.execute(
                "UPDATE collection_item SET image_front_url=%s,image_back_url=%s WHERE id=%s",
                ("/uploads/release-front.jpg", "/uploads/release-back.jpg", item),
            )
            service = PurchaseCostService()
            result = await service.resolve_search(
                conn, owner, item, captures, True, preview_only=True,
            )
            assert not result["trace"]["commit"]["written"]
            assert await service.audit(conn, owner, item) is None
            if case in {"no_competitor_photo", "multi_unit_competitor"}:
                assert result["status"] == "unmatched", result
                assert any(i["code"] == "candidate_identity_incomplete" for i in result["verification_issues"])
                return
            if case in {"display_only", "in_transit", "wrong_gallery"}:
                assert result["status"] == "unmatched", result
                return
            if case == "two_matches":
                assert result["status"] == "needs_confirmation", result
                assert len(result["candidates"]) == 2
            else:
                assert result["status"] == "matched", result
            proof = result["candidates"][0]
            assert proof["match_method"] == "inferred" and proof["match_basis"] == "corroborated"
            assert proof["inference_warnings"] and proof["seller_title_conflicts"] == ["产品或子系列冲突"]
            assert len(proof["image_urls"]) == 2
            scope = {capture.external_order_id for capture in captures}

            async def confirm():
                return await service.confirm(
                    conn, owner, item, UUID(proof["unit_id"]), proof["evidence_hash"],
                    automatic=True, order_scope=scope,
                )

            if case == "replaced_back":
                (uploads / "release-back.jpg").write_bytes(b"changed after preview")
            if case in {"two_matches", "replaced_back"}:
                with pytest.raises(ConflictError):
                    await confirm()
                assert await service.audit(conn, owner, item) is None
                return
            assert (await confirm())["status"] == "recorded"
            audit = await service.audit(conn, owner, item)
            assert audit["confirmation"] == "automatic" and not audit["manual_override"]
            assert (audit["current_price"], audit["current_shipping"]) == (Decimal(10), Decimal(1))
            assert audit["evidence"]["snapshot_at"] and audit["evidence"]["order_paid_total"] == "11.00"
            for key in ("title", "image_urls", "reasons", "seller_title_conflicts", "inference_warnings"):
                assert audit["evidence"][key] == proof[key]
            assert (await confirm())["status"] == "already_recorded"

    asyncio.run(run())
    detail = client.get(f"/v1/portfolio/items/{item}/detail").json()
    assert len(detail["transactions"]) == int(case == "paid")
