"""A field step may overlap two independent reads, never two SQL writers."""

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_purchase_cost_archive import picture

from card_platform import purchase_cost_service as service
from card_platform.config import Settings
from card_platform.purchase_cost_archive import PurchaseArchive
from card_platform.purchase_cost_images import PurchaseImageObserver, digest, observation_binding


@pytest.fixture
def field(monkeypatch, tmp_path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    data = picture()
    (uploads / "front.png").write_bytes(data)
    settings = Settings(vision_api_key="fixture", upload_dir=str(uploads),
                        purchase_cost_archive_dir=str(tmp_path / "archive"))
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    owner, item = uuid4(), uuid4()
    archive = PurchaseArchive.configured(settings, owner)
    card = {"image_front_url": "/uploads/front.png",
            "image_content_hashes": {"front": hashlib.sha256(data).hexdigest()}}
    rows = [
        dict(unit_id=str(uuid4()), order_id=str(2000 + i), item_id=str(1000 + i),
             evidence_hash=str(i) * 64, item_url=f"https://cardhobby.com.cn/market/item/{1000 + i}",
             image_urls=[f"https://images.cardhobby.com/{i}.png"], title="Fixture",
             automatic=False, recalled=True, conflicts=[], missing=[], reasons=["产品一致"])
        for i in range(4)
    ]
    conn = AsyncMock()
    conn.execute.return_value.fetchone.return_value = None
    state = SimpleNamespace(rows=rows, card=card, conn=conn, calls=[], finished=[], readers=[],
                            active=set(), peak=0, hook=None)

    async def model(self, card, row, order_hash, targets, images, gallery):
        index = rows.index(row)
        state.calls.append(index)
        state.readers.append(self)
        state.active.add(index)
        state.peak = max(state.peak, len(state.active))
        try:
            if state.hook:
                await state.hook(index)
            else:
                await asyncio.sleep(0)
            binding = observation_binding(card, row["item_id"], order_hash,
                                          [hashlib.sha256(b).hexdigest() for b in targets],
                                          [hashlib.sha256(b).hexdigest() for b in images])
            binding["gallery_sha256"] = digest(gallery)
            return dict(source="purchase_multi_image", verdict="uncertain", cost_authorized=False,
                        evidence_binding=binding, reasons=["photo_scope_incomplete"])
        finally:
            state.active.remove(index)
            state.finished.append(index)

    async def run():
        for row in rows:
            gallery = dict(image_urls=row["image_urls"], source_url=row["item_url"])
            archive.save_gallery(row, gallery, [data])
        return await service.PurchaseCostService().observe_purchase_field(
            conn, owner, item, card, rows, []
        )

    monkeypatch.setattr(PurchaseImageObserver, "observe_bytes", model)
    state.run = run
    return state


def assert_gate(field, result, codes):
    assert [issue["code"] for issue in result["issues"]] == codes
    assert [issue["order_id"] for issue in result["issues"]] == [
        row["order_id"] for row in field.rows
    ]
    gates = [
        args[3].obj for call in field.conn.execute.await_args_list
        for sql, args in [call.args]
        if sql.startswith("INSERT") and args[2] == service.FIELD_GATE_KEY
    ]
    assert len(gates) == 1 and gates[0]["status"] == "incomplete"
    assert gates[0]["pending_item_refs"] == service.field_refs(field.rows)


UNKNOWN = "multi_photo_identity_unconfirmed"
PENDING = "multi_photo_pending"


@pytest.mark.asyncio
async def test_distinct_reads_overlap_but_order_and_budget_survive_one_failure(field):
    second_started = asyncio.Event()

    async def finish_second_first(index):
        if index == 0:
            await asyncio.wait_for(second_started.wait(), timeout=5)
        elif index == 1:
            second_started.set()
            raise ValueError("fixture")

    field.hook = finish_second_first
    result = await field.run()
    assert field.calls == [0, 1] and field.finished == [1, 0]
    assert field.peak == 2 and field.readers[0] is not field.readers[1]
    assert result["new_observations"] == 1 and result["untried_candidates"] == 2
    assert_gate(field, result, [UNKNOWN, "multi_photo_observation_failed", PENDING, PENDING])


@pytest.mark.asyncio
async def test_pair_cache_hit_leaves_both_slots_available_and_replays_in_order(field):
    # Prime an exact pair while all rows have the same attempt count.
    original = field.rows[:]
    field.rows[:] = original[:1]
    await field.run()
    observer = field.readers[0]
    for row in original[1:]:
        observer.record_attempt(field.card, row, row["evidence_hash"])
    field.rows[:] = original
    field.calls.clear()
    field.conn.execute.reset_mock()
    result = await field.run()
    assert field.calls == [1, 2]
    assert field.peak == 2
    assert result["new_observations"] == 2
    assert [r["item_id"] for r in result["observations"]] == [r["item_id"] for r in original[:3]]
    assert_gate(field, result, [UNKNOWN, UNKNOWN, UNKNOWN, PENDING])


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["item_id", "image_urls"])
async def test_related_reads_never_overlap_or_lose_their_place(field, key):
    field.rows[1][key] = field.rows[0][key]
    result = await field.run()
    assert field.calls == [0, 1] and field.peak == 1
    assert result["new_observations"] == 2 and result["untried_candidates"] == 2
    assert_gate(field, result, [UNKNOWN, UNKNOWN, PENDING, PENDING])


@pytest.mark.asyncio
async def test_field_cancellation_joins_both_reads_before_returning(field):
    both_started = asyncio.Event()
    blocked = asyncio.Event()

    async def block(index):
        if len(field.active) == 2:
            both_started.set()
        await blocked.wait()

    field.hook = block
    task = asyncio.create_task(field.run())
    try:
        await asyncio.wait_for(both_started.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        blocked.set()
    assert not field.active and sorted(field.finished) == [0, 1]
    field.conn.execute.assert_not_awaited()
    assert [field.readers[0].attempt_count(field.card, row, row["evidence_hash"])
            for row in field.rows] == [1, 1, 0, 0]
