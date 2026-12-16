"""Primary and supplemental purchase checks share the same provider limit."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_purchase_cost_archive import picture
from test_purchase_cost_images import evidence, field
from test_purchase_cost_stamp import stamp_pair
from test_purchase_cost_texture import texture_pair

from card_platform import purchase_cost_stamp
from card_platform.config import Settings
from card_platform.purchase_cost_images import PurchaseImageObserver


@pytest.fixture
def readers(tmp_path):
    settings = Settings(
        vision_api_key="fixture",
        vision_base_url="https://fixture.invalid/v1",
        valuation_visual_concurrency=1,
        upload_dir=str(tmp_path),
    )
    return PurchaseImageObserver(settings), PurchaseImageObserver(settings)


async def texture_check(observer):
    card, line, decision = texture_pair()
    line["title"] = "Fixture"
    decision.update(
        verdict="uncertain",
        reasons=["fixed_finish_evidence_required"],
        independent_confirmation=None,
    )
    return await observer._review_texture(
        card, line, [b"a", b"b"], [b"c", b"d"], decision, cached=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["primary", "cached_stamp", "cached_texture"])
async def test_every_finish_confirmation_uses_other_readers_model_slot(
    readers, monkeypatch, source
):
    observer, peer = readers
    slots = peer.verifier._slots("models")
    checks = []

    async def finish(target, mime, candidate, binding):
        checks.append(slots.locked())
        return None

    monkeypatch.setattr(observer.verifier, "_confirm_unknown_finish", finish)
    async with asyncio.timeout(5):
        if source == "primary":
            primary = evidence([field("card_number", "77")], [field("card_number", "77")])
            primary.finish_match = primary.finish_basis = "unknown"
            message = SimpleNamespace(content=primary.model_dump_json(by_alias=True))
            reply = SimpleNamespace(choices=[SimpleNamespace(message=message)])
            monkeypatch.setattr(
                observer.verifier.client.chat.completions, "create", AsyncMock(return_value=reply)
            )
            photos = [picture(), picture()]
            await observer.observe_bytes(
                {},
                {"item_id": "123", "title": "Fixture"},
                "order",
                photos,
                photos,
                {"image_urls": ["a", "b"]},
            )
        elif source == "cached_stamp":
            card, line, decision = stamp_pair()
            readings = decision.pop("stamp_review")
            decision.pop("independent_confirmation")
            blind = AsyncMock(side_effect=[readings["target"], readings["candidate"]])
            monkeypatch.setattr(purchase_cost_stamp, "read_stamp", blind)
            await observer._supplement_pair(
                card, line, [b"a", b"b"], [b"c", b"d"], decision, cached=True
            )
        else:
            await texture_check(observer)
    assert checks == [True]
    assert not slots.locked()


@pytest.mark.asyncio
async def test_cancel_while_waiting_for_finish_slot_does_not_call_provider(readers, monkeypatch):
    observer, peer = readers
    finish = AsyncMock(return_value=None)
    monkeypatch.setattr(observer.verifier, "_confirm_unknown_finish", finish)
    slots = peer.verifier._slots("models")
    async with slots:
        waiting = asyncio.create_task(texture_check(observer))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        finish.assert_not_awaited()
    async with asyncio.timeout(5):
        await texture_check(observer)
    finish.assert_awaited_once()
    assert not slots.locked()
