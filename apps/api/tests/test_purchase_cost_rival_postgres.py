"""An incomplete title may earn a bound exclusion, never a second positive vote."""

import asyncio
import os
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from purchase_cost_image_fixtures import paired_observation
from test_purchase_cost_multi_field_postgres import capture
from test_purchase_cost_postgres import client as postgres_client
from test_purchase_cost_postgres import register

from card_platform.config import get_settings
from card_platform.ingestion.cardhobby_public_item import canonical_public_item_url
from card_platform.purchase_cost import OrderCapture
from card_platform.purchase_cost_images import (
    ObservationPending,
    PurchaseImageObserver,
    PurchaseObservation,
    digest,
    evaluate_observation,
)
from card_platform.purchase_cost_service import FIELD_GATE_KEY, PurchaseCostService
from card_platform.repository import ConflictError

client = postgres_client
pytestmark = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs isolated DB")


def receipt(index, case):
    raw = capture(index, quantity=2 if index and case == "quantity" else 1).model_dump(mode="json")
    raw["source_url"] = f"https://cardhobby.com.cn/Order/detail/{raw['external_order_id']}"
    raw["paid_total"] = raw["displayed_total"]
    line = raw["lines"][0]
    line["title"] = "2025 Topps Example Player" if index else "Topps Chrome Example Player"
    if index and case == "unverified_total":
        raw["paid_total"] = None
    if index and case == "shipping":
        raw["status"] = "待收货"
    line["image_urls"] = (
        []
        if index and case == "missing_image"
        else [f"https://images.cardhobby.com/front-{index}.jpg"]
    )
    return OrderCapture.model_validate(raw)


def pair(card, line, order_hash, case):
    def back(number):
        return [
            {"kind": k, "value": v, "text": v, "photo": 1, "origin": "printed"}
            for k, v in (("card_number", number), ("player", "Example Player"), ("brand", "Topps"))
        ]

    base = paired_observation(card, line, order_hash)
    data = base["observations"]
    data["target_fields"] = back("Fixture-17")
    data["candidate_fields"] = back("Fixture-17" if case == "same" else "Fixture-28")
    if case != "same":
        data["design_match"] = "different"
    gallery = {
        "source_url": (
            canonical_public_item_url(line["item_url"])
            if case != "wrong_gallery"
            else "https://cardhobby.com.cn/market/item/999"
        ),
        "primary_image_url": line["image_urls"][0],
        "image_urls": [
            line["image_urls"][0],
            f"https://images.cardhobby.com/{line['item_id']}-back.jpg",
        ],
    }
    binding = {**base["evidence_binding"], "gallery_sha256": digest(gallery)}
    if line["item_id"] != "910002" and case != "shared_back":
        binding["candidate_sha256"] = ["c" * 64, "d" * 64]
    if line["item_id"] == "910004":
        binding["candidate_sha256"] = ["e" * 64, "f" * 64]
    result = evaluate_observation(
        PurchaseObservation.model_validate(data), card, binding["candidate_sha256"]
    )
    if case == "uncertain":
        result.update(verdict="uncertain", reasons=["repair_dropped_identity_observation"])
    return dict(**result, source="purchase_multi_image", gallery=gallery, evidence_binding=binding)


@pytest.mark.parametrize(
    "case",
    [
        "different",
        "same",
        "uncertain",
        "wrong_gallery",
        "missing_image",
        "quantity",
        "shared_back",
        "two",
        "shipping",
        "unverified_total",
    ],
)
def test_missing_product_rival_cannot_become_a_positive_on_retry(client, monkeypatch, case):
    owner = UUID(register(client))
    created = client.post(
        "/v1/portfolio/items",
        json={
            "owner_id": str(owner),
            "card": {
                "player_name": "Example Player",
                "brand_name": "Topps",
                "product_name": "Chrome",
                "season_start": 2025,
                "card_number": "Fixture-17",
            },
        },
    )
    assert created.status_code == 201, created.text
    item = UUID(created.json()["id"])
    uploads = get_settings().resolved_upload_dir
    for side in ("front", "back"):
        (uploads / f"rival-{side}.jpg").write_bytes(f"fixture-{side}".encode())

    primary, rival = (receipt(i, case) for i in (0, 1))
    primary_id, rival_id = primary.lines[0].item_id, rival.lines[0].item_id
    orders = [primary, rival]
    if case == "two":
        orders.append(receipt(2, case))
    scope = {order.external_order_id for order in orders}
    eligible = case not in {"missing_image", "quantity", "unverified_total"}
    calls = []

    async def observe(self, card, line, order_hash):
        calls.append((line["item_id"], line.get("rejection_only", False)))
        if line["item_id"] == primary_id:
            return pair(card, line, order_hash, "same")
        if not retry or (case == "two" and line["item_id"] == "910004" and retry == 1):
            raise ObservationPending("fixture step budget exhausted")
        return pair(card, line, order_hash, case)

    monkeypatch.setattr(PurchaseImageObserver, "observe", observe)
    retry = 0

    async def run():
        nonlocal retry
        async with await AsyncConnection.connect(
            os.environ["TEST_DATABASE_URL"], row_factory=dict_row
        ) as conn:
            await conn.execute(
                "UPDATE collection_item SET image_front_url=%s,image_back_url=%s WHERE id=%s",
                ("/uploads/rival-front.jpg", "/uploads/rival-back.jpg", item),
            )
            service = PurchaseCostService()

            async def preview():
                result = await service.resolve_search(
                    conn, owner, item, orders, True, preview_only=True
                )
                assert not result["trace"]["commit"]["written"]
                assert await service.audit(conn, owner, item) is None
                return result

            initial = await preview()
            assert initial["status"] == "unmatched"
            pending = [
                r["item_id"]
                for r in initial["verification_issues"]
                if r["code"] == "multi_photo_pending"
            ]
            assert sorted(pending) == ([o.lines[0].item_id for o in orders[1:]] if eligible else [])
            choices = await service.candidates(conn, owner, item, ignore_field_gate=True)
            (selected,) = [r for r in choices["candidates"] if r["automatic"]]
            assert selected["item_id"] == primary_id
            assert selected["visual_inference"]["source"] == "purchase_multi_image"
            assert selected["visual_inference"]["verdict"] == "same"
            calls.clear()
            retry = 1
            result = await preview()
            if case == "two":
                assert result["status"] == "unmatched"
                assert [
                    i["item_id"]
                    for i in result["verification_issues"]
                    if i["code"] == "multi_photo_pending"
                ] == ["910004"]
                calls.clear()
                retry = 2
                result = await preview()
                assert ("910004", True) in calls
            assert all(
                issue["code"] != "multi_photo_pending"
                for issue in result.get("verification_issues", [])
            )
            assert (primary_id, False) in calls
            if not eligible:
                assert all(key != rival_id for key, _ in calls)
            else:
                assert (rival_id, True) in calls
            decisions = await (
                await conn.execute(
                    """SELECT fingerprint,decision FROM cardhobby_cost_visual_inference
                WHERE owner_id=%s AND collection_item_id=%s""",
                    (owner, item),
                )
            ).fetchall()
            gate = [r["decision"] for r in decisions if r["fingerprint"] == FIELD_GATE_KEY]
            assert sum(r["decision"].get("verdict") == "same" for r in decisions) == 1
            choices = await service.candidates(conn, owner, item, ignore_field_gate=True)
            assert [r["item_id"] for r in choices["candidates"] if r["automatic"]] == [primary_id]

            async def confirm():
                return await service.confirm(
                    conn,
                    owner,
                    item,
                    UUID(selected["unit_id"]),
                    selected["evidence_hash"],
                    automatic=True,
                    order_scope=scope,
                )

            if case in {"different", "two", "shipping"}:
                assert result["status"] == "matched" and not gate, result
                assert result["candidates"][0]["item_id"] == primary_id
                assert (await confirm())["status"] == "recorded"
                assert (await confirm())["status"] == "already_recorded"
            else:
                assert result["status"] == "unmatched" and result["verification_issues"], result
                assert {r["item_id"] for r in gate[0]["pending_item_refs"]} == {
                    primary_id,
                    rival_id,
                }
                with pytest.raises(ConflictError):
                    await confirm()
                assert await service.audit(conn, owner, item) is None

    asyncio.run(run())
    detail = client.get(f"/v1/portfolio/items/{item}/detail").json()
    assert len(detail["transactions"]) == int(case in {"different", "two", "shipping"})
