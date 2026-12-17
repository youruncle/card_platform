"""The real service must use OCR discovery and rebuild, not bypass, legacy scope."""

import asyncio
import copy
import os
from uuid import UUID
import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from card_platform.config import get_settings
from card_platform.purchase_cost import OrderCapture
from card_platform.purchase_cost_archive import PurchaseArchive
from card_platform.ingestion.cardhobby_public_item import canonical_public_item_url
from card_platform.purchase_cost_images import PurchaseImageObserver, digest
from card_platform.purchase_cost_service import FIELD_GATE_KEY, PurchaseCostService
from purchase_cost_image_fixtures import paired_observation
from test_purchase_cost_multi_field_postgres import capture
from test_purchase_cost_postgres import client as _postgres_client, register

client = _postgres_client
pytestmark = pytest.mark.skipif(
    "TEST_DATABASE_URL" not in os.environ, reason="requires isolated PostgreSQL"
)


@pytest.mark.parametrize(
    "change",
    [
        "complete",
        "removed",
        "missing_image",
        "observation_failure",
        "occupied",
        "occupied_different",
        "occupied_uncertain",
        "occupied_integrity",
        "explicit_occupied_different",
        "explicit_occupied",
        "explicit_occupied_uncertain",
        "explicit_occupied_integrity",
        "explicit_occupied_missing_image",
        "explicit_occupied_wrong_gallery",
        "explicit_occupied_unbound",
        "explicit_occupied_stale",
        "explicit_occupied_multiple",
        "explicit_occupied_collect_pack",
        "explicit_occupied_mixed_photos",
        "explicit_occupied_shared_back",
        "text_automatic_uncertain",
    ],
)
def test_pending_field_requires_all_pairs_and_never_reassigns_occupied_items(
    client, monkeypatch, change
):
    explicit = change.startswith("explicit_")
    change = change.removeprefix("explicit_")
    owner = UUID(register(client))
    response = client.post(
        "/v1/portfolio/items",
        json=dict(
            owner_id=str(owner),
            card=dict(
                player_name="Example Player",
                brand_name="Topps",
                product_name="Chrome",
                season_start=2025,
                card_number="Fixture-17",
            ),
            serial_number=26,
            serial_total=75,
            is_numbered=True,
        ),
    )
    assert response.status_code == 201, response.text
    item = UUID(response.json()["id"])
    (get_settings().resolved_upload_dir / "fusion.jpg").write_bytes(b"bound-observer-fixture")
    original = capture().model_dump(mode="json")
    if change in ("removed", "missing_image") or change.startswith("occupied"):
        other = capture(1).lines[0].model_dump(mode="json")
        original["lines"].append(other)
        original["displayed_total"] = "21.00"
    if change == "text_automatic_uncertain":
        original["lines"][0]["title"] = "2025 Topps Chrome Example Player #Fixture-17 26/75"
    other_item = None
    if change.startswith("occupied"):
        created_other = client.post(
            "/v1/portfolio/items",
            json=dict(
                owner_id=str(owner),
                card=dict(
                    player_name="Other Player",
                    brand_name="Topps",
                    product_name="Chrome",
                    season_start=2025,
                ),
            ),
        )
        assert created_other.status_code == 201
        other_item = UUID(created_other.json()["id"])
    current = copy.deepcopy(original)
    if change == "removed":
        current["lines"].pop()
        current["displayed_total"] = "11.00"
    if change in ("missing_image", "occupied_missing_image"):
        current["lines"][1]["image_urls"] = []
    if change == "occupied_multiple":
        current["lines"][1]["quantity"] = 2
        current["displayed_total"] = "31.00"
    if change == "occupied_collect_pack":
        current.update(
            shipping=None, shipping_method="sf_collect", displayed_total="20.00",
            paid_total="20.00", shipping_card_counts={current["lines"][1]["item_id"]: 2},
        )
    if change == "occupied_stale":
        current["fetched_at"] = "2025-09-01T23:59:59Z"
        current["lines"][1]["title"] += " Old listing"

    observed = []

    async def observe(self, card, line, order_hash):
        observed.append(line["item_id"])
        if change == "observation_failure":
            raise TimeoutError("fixture")
        d = paired_observation(card, line, order_hash)
        if change.startswith("occupied") and line["item_id"] == original["lines"][1]["item_id"]:
            if change not in ("occupied", "occupied_uncertain"):
                gallery = dict(
                    source_url=canonical_public_item_url(line["item_url"]),
                    image_urls=[line["image_urls"][0], "https://images.cardhobby.com/back.jpg"],
                )
                d["gallery"] = gallery
                d["evidence_binding"]["gallery_sha256"] = digest(gallery)
                d["evidence_binding"]["candidate_sha256"] = [
                    "c" * 64, ("b" if change == "occupied_shared_back" else "d") * 64,
                ]
                for f in d["observations"]["candidate_fields"]:
                    if f["kind"] == "card_number":
                        f["text"] = f["value"] = "Other-18"
                d = {**d, "verdict": "different", "reasons": ["printed_card_number_conflict"]}
                if change == "occupied_integrity":
                    d = {**d, "verdict": "uncertain", "reasons": ["repair_dropped_identity_observation"]}
                if change == "occupied_wrong_gallery":
                    gallery["image_urls"][1] = "https://images.cardhobby.com/changed.jpg"
                if change == "occupied_mixed_photos":
                    d["observations"]["front_back_consistent"] = False
                if change == "occupied_unbound":
                    d = dict(source="cost_visual_inference", verdict="different", confidence=".99")
            elif change == "occupied_uncertain":
                d = {**d, "verdict": "uncertain", "reasons": ["independent_finish_unconfirmed"]}
        if change == "text_automatic_uncertain":
            d = {**d, "verdict": "uncertain", "reasons": ["independent_finish_unconfirmed"]}
        return d

    monkeypatch.setattr(PurchaseImageObserver, "observe", observe)
    from card_platform.cardhobby_account_api import account_service

    async def fresh_archive(*args, **kwargs):
        return [current]

    monkeypatch.setattr(type(account_service()), "archive_orders", fresh_archive)
    a = PurchaseArchive.configured(get_settings(), owner)
    a.save_page(dict(account_key="a" * 64, orders=[current], complete=True, next_cursor=None), None)

    async def run():
        async with await psycopg.AsyncConnection.connect(
            os.environ["TEST_DATABASE_URL"], row_factory=dict_row
        ) as conn:
            await conn.execute(
                "UPDATE collection_item SET image_front_url=%s WHERE id=%s",
                ("/uploads/fusion.jpg", item),
            )
            service = PurchaseCostService()
            if change == "occupied_collect_pack":
                await conn.execute(
                    "INSERT INTO cardhobby_account(owner_id,collect_shipping_default) VALUES(%s,18)",
                    (owner,),
                )
            await service.sync(conn, owner, [OrderCapture.model_validate(original)])
            if change.startswith("occupied"):
                unit = await (
                    await conn.execute(
                        "SELECT u.id,o.evidence_hash FROM cardhobby_purchase_unit u JOIN cardhobby_purchase_order o ON o.id=u.order_id WHERE u.owner_id=%s AND u.item_id=%s",
                        (owner, original["lines"][1]["item_id"]),
                    )
                ).fetchone()
                tx = await (
                    await conn.execute(
                        "INSERT INTO card_transaction(collection_item_id,transaction_type,transacted_at,quantity,unit_price,fee_amount,currency) VALUES(%s,'buy',now(),1,10,0,'CNY') RETURNING id",
                        (other_item,),
                    )
                ).fetchone()
                await conn.execute(
                    "INSERT INTO cardhobby_cost_assignment(owner_id,collection_item_id,unit_id,evidence_hash,confirmation,transaction_id,evidence,card_price,shipping,confidence) VALUES(%s,%s,%s,%s,'automatic',%s,%s,10,0,1)",
                    (owner, other_item, unit["id"], unit["evidence_hash"], tx["id"], Jsonb({})),
                )
            scope = dict(
                source="cost_candidate_field", status="incomplete",
                pending_order_ids=[original["external_order_id"]],
            )
            if explicit:
                scope.update(scope_version=2, pending_item_refs=[
                    dict(order_id=original["external_order_id"], item_id=line["item_id"])
                    for line in original["lines"]
                ])
            await conn.execute(
                "INSERT INTO cardhobby_cost_visual_inference(owner_id,collection_item_id,fingerprint,decision) VALUES(%s,%s,%s,%s)",
                (
                    owner,
                    item,
                    FIELD_GATE_KEY,
                    Jsonb(scope),
                ),
            )
            result = await service.resolve_search(
                conn, owner, item, [OrderCapture.model_validate(current)], True
            )
            transactions = await (
                await conn.execute(
                    "SELECT id FROM card_transaction WHERE collection_item_id=%s", (item,)
                )
            ).fetchall()
            gate = await (
                await conn.execute(
                    "SELECT decision FROM cardhobby_cost_visual_inference WHERE owner_id=%s AND collection_item_id=%s AND fingerprint=%s",
                    (owner, item, FIELD_GATE_KEY),
                )
            ).fetchone()
            if change in ("complete", "occupied_different"):
                assert result["status"] == "recorded", result
                assert result["recorded"]["item_id"] == original["lines"][0]["item_id"]
                assert len(transactions) == 1 and gate is None
            else:
                assert result["status"] == "unmatched", result
                assert transactions == [] and gate
                assert gate["decision"]["pending_item_refs"]
                if change == "occupied":
                    assert (
                        dict(
                            order_id=original["external_order_id"],
                            item_id=original["lines"][1]["item_id"],
                        )
                        in gate["decision"]["pending_item_refs"]
                    )
            if change in ("occupied", "occupied_uncertain", "occupied_integrity", "text_automatic_uncertain"):
                retried = await service.resolve_search(
                    conn, owner, item, [OrderCapture.model_validate(current)], True
                )
                assert retried["status"] == "unmatched", retried
                assert not await (
                    await conn.execute(
                        "SELECT id FROM card_transaction WHERE collection_item_id=%s", (item,)
                    )
                ).fetchall()
            if change.startswith("occupied"):
                if change in ("occupied_missing_image", "occupied_multiple", "occupied_stale", "occupied_collect_pack"):
                    assert original["lines"][1]["item_id"] not in observed
                if change == "occupied":
                    assert not await (await conn.execute(
                        """SELECT 1 FROM cardhobby_cost_visual_inference WHERE owner_id=%s
                           AND collection_item_id=%s AND decision->>'verdict'='same'
                           AND decision->'evidence_binding'->>'item_id'=%s""",
                        (owner, item, original["lines"][1]["item_id"]),
                    )).fetchone()
                assert len(await (await conn.execute(
                    "SELECT id FROM card_transaction WHERE collection_item_id=%s", (other_item,)
                )).fetchall()) == 1
                assert (await (await conn.execute(
                    "SELECT collection_item_id FROM cardhobby_cost_assignment WHERE unit_id=%s", (unit["id"],)
                )).fetchone())["collection_item_id"] == other_item
            if change == "occupied_different":
                assert original["lines"][1]["item_id"] in observed
            await conn.commit()

    asyncio.run(run())
