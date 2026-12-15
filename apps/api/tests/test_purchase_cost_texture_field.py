"""A finish difference can exclude one competitor, never the rest of the field."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from purchase_cost_image_fixtures import paired_observation
from test_purchase_cost_texture import texture_pair

from card_platform.purchase_cost_archive import PurchaseArchive
from card_platform.purchase_cost_images import ObservationPending, PurchaseImageObserver
from card_platform.purchase_cost_inference import apply_inference
from card_platform.purchase_cost_service import FIELD_GATE_KEY, PurchaseCostService, field_refs


@pytest.mark.asyncio
@pytest.mark.parametrize("case,issue", [
    ("verified_texture", None),
    ("reflection", "multi_photo_identity_unconfirmed"),
    ("wrong_gallery", "multi_photo_identity_unconfirmed"),
    ("stale_front", "multi_photo_identity_unconfirmed"),
    ("pending_peer", "multi_photo_pending"),
])
async def test_only_verified_texture_difference_clears_complete_field(monkeypatch, case, issue):
    card, match, decision = texture_pair()
    competitor = dict(match, order_id="order", unit_id=str(uuid4()), title="Similar finish")
    chosen = dict(competitor, unit_id=str(uuid4()), item_id="90001", title="Matching finish",
                  item_url="https://cardhobby.com.cn/market/item/90001",
                  image_urls=["https://images.cardhobby.com/chosen.jpg"],
                  reasons=["产品一致"], conflicts=[], missing=["平行完整名称"])
    positive = paired_observation(card, chosen, chosen["evidence_hash"])
    assert apply_inference(card, chosen, positive)["automatic"]
    rows = [chosen, competitor]
    if case == "reflection":
        decision["observations"]["finish_basis"] = "reflection"
    elif case == "wrong_gallery":
        competitor["item_url"] = "https://cardhobby.com.cn/market/item/90002"
    elif case == "stale_front":
        proof = decision["independent_confirmation"]
        proof["evidence_binding"] = dict(proof["evidence_binding"], order_hash="stale")
    elif case == "pending_peer":
        rows.append(dict(competitor, unit_id=str(uuid4()), item_id="90003",
                         item_url="https://cardhobby.com.cn/market/item/90003",
                         image_urls=["https://images.cardhobby.com/pending.jpg"]))

    async def observe(self, identity, line, order_hash):
        if line["unit_id"] == chosen["unit_id"]:
            return positive
        if line["unit_id"] == competitor["unit_id"]:
            return decision
        raise ObservationPending()

    monkeypatch.setattr(PurchaseImageObserver, "observe", observe)
    monkeypatch.setattr(PurchaseArchive, "configured", lambda *_: None)
    conn = AsyncMock()
    owner, item = uuid4(), uuid4()
    conn.execute.return_value.fetchone.return_value = {
        "decision": {"status": "incomplete", "scope_version": 2, "pending_item_refs": field_refs(rows)}
    }
    result = await PurchaseCostService().observe_purchase_field(conn, owner, item, card, rows, [])
    assert [(i["item_id"], i["code"]) for i in result["issues"]] == (
        [(rows[-1]["item_id"], issue)] if issue else []
    )
    writes = []
    for call in conn.execute.await_args_list:
        sql, args = call.args
        if args[:3] == (owner, item, FIELD_GATE_KEY) and not sql.startswith("SELECT"):
            writes.append((sql.split()[0], args))
    assert len(writes) == 1
    verb, args = writes[0]
    if issue:
        assert verb == "INSERT"
        gate = args[3].obj
        assert gate["status"] == "incomplete"
        assert gate["pending_item_refs"] == field_refs(rows)
    else:
        assert verb == "DELETE"
        assert result["observations"][-1]["reasons"] == ["fixed_texture_conflict"]


@pytest.mark.asyncio
async def test_photo_failure_keeps_gate_and_logs_only_redacted_diagnostics(monkeypatch, caplog):
    card, match, _ = texture_pair()
    row = dict(match, order_id="order", unit_id=str(uuid4()), title="Listing")

    async def fail(*args):
        try:
            raise ValueError("private order URL")
        except ValueError as cause:
            raise RuntimeError("private model input") from cause

    monkeypatch.setattr(PurchaseImageObserver, "observe", fail)
    monkeypatch.setattr(PurchaseArchive, "configured", lambda *_: None)
    conn = AsyncMock()
    conn.execute.return_value.fetchone.return_value = None
    result = await PurchaseCostService().observe_purchase_field(conn, uuid4(), uuid4(), card, [row], [])
    assert result["issues"][0]["code"] == "multi_photo_observation_failed"
    assert "RuntimeError" in caplog.text and "private" not in caplog.text
    assert caplog.records[-1].exc_info[2] is None
    assert caplog.records[-1].exc_info[1].__context__ is None
