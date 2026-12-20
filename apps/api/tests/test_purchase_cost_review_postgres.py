"""Inventory-wide purchase review against an isolated DB and invented receipts."""

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import pytest

from card_platform.config import get_settings
from card_platform.purchase_cost_archive import PurchaseArchive
from card_platform.repository import ConflictError, PortfolioRepository
from test_cardhobby_account import CREDENTIALS
from test_cardhobby_account_postgres import remote as mock_account
from test_purchase_cost_postgres import client as postgres_client
from test_purchase_cost_postgres import order, register

client = postgres_client
remote = mock_account
pytestmark = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs isolated DB")
REVIEW = "/v1/purchase-cost/review"


def stock(client, owner, *, zero=False, source=None):
    payload = dict(
        owner_id=owner,
        card=dict(
            player_name="Test Player", brand_name="Topps", product_name="NBA Hoops",
            season_start=2025, insert_name="Bounce House", parallel_name="Gold", card_number="8721",
        ),
    )
    if zero:
        payload["purchase"] = dict(transacted_at="2025-01-01T00:00:00Z", price="0", currency="CNY")
    if source:
        payload["notes"] = f"购入来源：{source}"
    result = client.post("/v1/portfolio/items", json=payload)
    assert result.status_code == 201, result.text
    return result.json()["id"]


def receipt(n, price="10.00", *, quantity=1):
    item_id, order_id = str(920000 + n), str(910000 + n)
    capture = order(
        item_id, order_id, quantity, title="2025 Topps NBA Hoops Test Player Gold Bounce House 卡号 8721",
    )
    capture["source_url"] = f"https://cardhobby.com.cn/Order/detail/{order_id}"
    total = Decimal(price) * quantity + Decimal(capture["shipping"])
    capture["displayed_total"] = capture["paid_total"] = str(total)
    capture["lines"][0].update(
        unit_price=price, image_urls=[f"https://images.cardhobby.com/{item_id}.jpg"],
    )
    return capture


def sync(client, *orders):
    result = client.post("/v1/purchase-cost/sync", json={"orders": orders})
    assert result.status_code == 200, result.text


def review(client):
    result = client.get(REVIEW)
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["revision"] and data["automatic_available"], data["notice"]
    return data


def selection(row, candidate):
    return dict(item_id=row["item_id"], unit_id=candidate["unit_id"], evidence_hash=candidate["evidence_hash"])


def auto(client, data):
    return client.post(REVIEW + "/auto", json=dict(revision=data["revision"], limit=50))


def confirm(client, data, selections):
    return client.post(REVIEW + "/confirm", json=dict(revision=data["revision"], selections=selections))


def transactions(client, item_id):
    result = client.get(f"/v1/portfolio/items/{item_id}/detail")
    assert result.status_code == 200, result.text
    return result.json()["transactions"]


def audit(client, item_id):
    result = client.get(f"/v1/purchase-cost/items/{item_id}/audit")
    assert result.status_code == 200, result.text
    return result.json()


def test_interchangeable_cards_keep_distinct_real_prices_and_snapshots(client):
    owner = register(client)
    cards = [stock(client, owner) for _ in range(2)]
    orders = [receipt(1), receipt(2, "17.25")]
    sync(client, *orders)
    data = review(client)
    assert review(client) == data
    assert {row["item_id"] for row in data["rows"]} == set(cards)
    assert all(row["tier"] == "high" for row in data["rows"])
    assert len({row["suggested_unit_id"] for row in data["rows"]}) == 2
    assert not any(transactions(client, card) for card in cards)
    assert auto(client, data).json() == {"recorded": 2, "automatic": 2}
    assert auto(client, data).status_code == 409
    saved = [audit(client, card) for card in cards]
    assert {entry["card_price"] for entry in saved} == {"10.00", "17.25"}
    for row in data["rows"]:
        card = row["item_id"]
        entry = next(a for a in saved if a["collection_item_id"] == card)
        assert entry["confirmation"] == "automatic"
        proof = entry["evidence"]
        assert proof["unit_id"] == row["suggested_unit_id"]
        assert proof["allocation_method"] == "interchangeable"
        assert proof["review_tier"] == "high" and proof["competitors"] == 1
        captured = next(o for o in orders if o["external_order_id"] == proof["order_id"])
        assert proof["snapshot_at"] and proof["order_paid_total"] == captured["paid_total"]
        assert proof["image_urls"] == captured["lines"][0]["image_urls"]
        assert entry["card_price"] == captured["lines"][0]["unit_price"]
        assert entry["shipping"] == captured["shipping"]
        assert len(transactions(client, card)) == 1


def test_one_unit_cannot_fill_two_cards_even_via_manual_batch(client):
    owner = register(client)
    cards = [stock(client, owner) for _ in range(2)]
    sync(client, receipt(1))
    data = review(client)
    choices = [selection(row, row["candidates"][0]) for row in data["rows"]]
    assert choices[0]["unit_id"] == choices[1]["unit_id"]
    assert confirm(client, data, choices).status_code == 409
    assert not any(transactions(client, card) for card in cards)
    assert auto(client, data).json() == {"recorded": 1, "automatic": 1}
    assert sum(len(transactions(client, card)) for card in cards) == 1
    remaining, = review(client)["rows"]
    assert remaining["tier"] == "unmatched" and remaining["suggested_unit_id"] is None


def test_global_assignment_reserves_a_linked_source_for_the_only_possible_owner(client):
    owner = register(client)
    first, second = receipt(1), receipt(2, "17.25")
    flexible = stock(client, owner)
    linked = stock(client, owner, source=first["lines"][0]["item_url"])
    sync(client, first, second)
    assert auto(client, review(client)).json() == {"recorded": 2, "automatic": 2}
    for card, capture in [(flexible, second), (linked, first)]:
        proof = audit(client, card)["evidence"]
        assert proof["order_id"] == capture["external_order_id"]
        assert proof["allocation_method"] == "global"


def test_incomplete_identity_needs_user_selection(client):
    card = stock(client, register(client))
    capture = receipt(1)
    capture["lines"][0]["title"] = "2025 Topps NBA Hoops Test Player Gold 卡号 8721"
    sync(client, capture)
    data = review(client)
    row, = data["rows"]
    option, = row["candidates"]
    assert row["tier"] == option["review_tier"] == "review"
    assert option["review_reason"] and option["can_confirm"]
    assert auto(client, data).json() == {"recorded": 0, "automatic": 0}
    choice = selection(row, option)
    assert not transactions(client, card)
    assert confirm(client, data, [choice]).json() == {"recorded": 1, "automatic": 0}
    proof = audit(client, card)["evidence"]
    assert proof["review_tier"] == "review" and proof["allocation_method"] == "manual"


def test_manual_batch_can_swap_suggestions_and_rolls_back_second_write_failure(client, monkeypatch):
    owner = register(client)
    cards = [stock(client, owner) for _ in range(2)]
    sync(client, receipt(1), receipt(2, "17.25"))
    data = review(client)
    choices = [
        selection(row, c) for row in data["rows"] for c in row["candidates"]
        if c["unit_id"] != row["suggested_unit_id"] and c["can_confirm"]
    ]
    assert len(choices) == 2
    tampered = [choices[0], dict(choices[1], evidence_hash="0" * 64)]
    assert confirm(client, data, tampered).status_code == 409
    assert not any(transactions(client, card) for card in cards)
    original = PortfolioRepository.add_transaction
    writes = []

    async def conflict_on_second(self, conn, item_id, *args, **kwargs):
        writes.append(item_id)
        if len(writes) == 2:
            raise ConflictError("fixture conflict")
        return await original(self, conn, item_id, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(PortfolioRepository, "add_transaction", conflict_on_second)
        assert confirm(client, data, choices).status_code == 409
    assert len(writes) == 2
    assert not any(transactions(client, card) or audit(client, card) for card in cards)
    assert confirm(client, data, choices).json() == {"recorded": 2, "automatic": 0}
    for choice in choices:
        entry = audit(client, choice["item_id"])
        assert entry["confirmation"] == "user_confirmed"
        assert entry["evidence"]["allocation_method"] == "manual"
        assert entry["evidence"]["unit_id"] == choice["unit_id"]


def test_price_change_invalidates_preview_and_manual_zero_is_protected(client):
    owner = register(client)
    manual, card = stock(client, owner, zero=True), stock(client, owner)
    before = transactions(client, manual)
    assert len(before) == 1 and Decimal(before[0]["unit_price"]) == 0
    sync(client, receipt(1))
    old = review(client)
    row, = old["rows"]
    assert row["item_id"] == card
    sync(client, receipt(1, "20.00"))
    assert auto(client, old).status_code == 409
    assert confirm(client, old, [selection(row, row["candidates"][0])]).status_code == 409
    assert not transactions(client, card)
    assert auto(client, review(client)).json() == {"recorded": 1, "automatic": 1}
    saved = audit(client, card)
    assert saved["card_price"] == "20.00"
    assert saved["evidence"]["allocation_method"] == "unique"
    assert transactions(client, manual) == before and audit(client, manual) is None


def test_review_cannot_read_or_consume_another_owners_unit(client):
    first = stock(client, register(client))
    sync(client, receipt(1))
    other, = review(client)["rows"]
    assert other["item_id"] == first
    client.cookies.clear()
    second = stock(client, register(client))
    data = review(client)
    row, = data["rows"]
    assert row["item_id"] == second and not row["candidates"]
    forged = [selection(row, other["candidates"][0])]
    assert confirm(client, data, forged).status_code == 409
    assert not transactions(client, second)


def test_fifty_selections_from_one_order_are_distinct_and_over_limit_is_atomic(client):
    owner = register(client)
    cards = [stock(client, owner) for _ in range(51)]
    sync(client, receipt(1, quantity=51))
    data = review(client)
    choices = [selection(row, row["candidates"][0]) for row in data["rows"]]
    assert len({c["unit_id"] for c in choices}) == len(cards)
    assert confirm(client, data, choices).status_code == 422
    oversized = dict(revision=data["revision"], limit=51)
    assert client.post(REVIEW + "/auto", json=oversized).status_code == 422
    assert confirm(client, data, choices[:50]).json()["recorded"] == 50
    remaining, = review(client)["rows"]
    assert remaining["item_id"] == choices[50]["item_id"]
    assert remaining["suggested_unit_id"] == choices[50]["unit_id"]
    assert not transactions(client, remaining["item_id"])


def test_simultaneous_confirms_write_each_transaction_exactly_once(client):
    owner = register(client)
    cards = [stock(client, owner) for _ in range(2)]
    sync(client, receipt(1), receipt(2, "17.25"))
    data = review(client)
    choices = [selection(row, row["candidates"][0]) for row in data["rows"]]
    ready = Barrier(2)

    def submit():
        ready.wait(timeout=10)
        return confirm(client, data, choices)

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(submit) for _ in range(2)]
        results = [request.result(timeout=30) for request in requests]
    assert sorted(r.status_code for r in results) == [200, 409]
    assert next(r.json()["recorded"] for r in results if r.status_code == 200) == 2
    assert all(len(transactions(client, card)) == 1 for card in cards)
    assert {audit(client, card)["unit_id"] for card in cards} == {c["unit_id"] for c in choices}


def test_expired_bound_archive_never_falls_back_to_database_receipts(client, remote):
    owner = register(client)
    card = stock(client, owner)
    capture = receipt(1)
    sync(client, capture)
    base = "/v1/purchase-cost/cardhobby"
    assert client.post(base + "/login", json=CREDENTIALS).status_code == 200
    try:
        calls = len(remote.requests)
        archive = PurchaseArchive.configured(get_settings(), owner)
        key = hashlib.sha256(f"{owner}:{CREDENTIALS['username']}".encode()).hexdigest()
        state = archive.save_page(
            dict(account_key=key, orders=[capture], complete=True, next_cursor=None), None,
        )
        data = review(client)
        row, = data["rows"]
        assert row["tier"] == "high"
        state["captured_at"] = "2000-01-01T00:00:00+00:00"
        archive.write("state", "0" * 64, state)
        stale = client.get(REVIEW).json()
        assert not stale["automatic_available"] and stale["notice"]
        assert not stale["rows"][0]["candidates"]
        assert auto(client, stale).status_code == 409
        assert confirm(client, data, [selection(row, row["candidates"][0])]).status_code == 409
        assert not transactions(client, card) and audit(client, card) is None
        assert len(remote.requests) == calls
    finally:
        assert client.delete(base + "/account").status_code == 204


def test_year_inference_is_labeled_in_the_batch_and_the_saved_snapshot(client):
    owner = register(client)
    cards = [stock(client, owner) for _ in range(2)]
    capture = receipt(1)
    capture["lines"][0]["title"] = "Topps NBA Hoops Test Player Gold Bounce House 卡号 8721"
    sync(client, capture)
    plan = review(client)
    first, remaining = plan["rows"]
    assert first["tier"] == "high" and remaining["tier"] == "review"
    assert first["candidates"][0]["match_method"] == "inferred"
    assert auto(client, plan).json() == {"recorded": 1, "automatic": 1}
    proof = audit(client, first["item_id"])["evidence"]
    assert proof["match_method"] == "inferred" and "缺年份" in proof["review_reason"]
    assert proof["order_paid_total"] == capture["paid_total"]
    assert sum(len(transactions(client, card)) for card in cards) == 1
