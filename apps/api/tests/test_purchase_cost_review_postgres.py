"""Inventory-wide purchase review against an isolated DB and invented receipts."""

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import BytesIO
from threading import Barrier

import psycopg
import pytest
from PIL import Image

from card_platform.config import get_settings
from card_platform.purchase_cost_archive import PurchaseArchive, fingerprint
from card_platform.purchase_cost_catalog import CONTRACT
from card_platform.repository import ConflictError, PortfolioRepository
from test_cardhobby_account import CREDENTIALS
from test_cardhobby_account_postgres import remote as mock_account
from test_purchase_cost_postgres import client as postgres_client
from test_purchase_cost_postgres import order, preview, register

client = postgres_client
remote = mock_account
pytestmark = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="needs isolated DB")
REVIEW = "/v1/purchase-cost/review"


def photo(role):
    colors = {"stock": "navy", "front": "blue", "back": "purple", "advertisement": "orange", "unknown": "gray"}
    data = BytesIO()
    if role in ("stock", "front"):
        # A textured paired card, rotated in the listing. Flat swatches aren't artwork.
        import random
        image = Image.frombytes("L", (96, 128), random.Random(372).randbytes(96 * 128)).resize((288, 384))
        if role == "front":
            image = image.transpose(Image.Transpose.ROTATE_90)
    else:
        image = Image.new("RGB", (96, 128), colors[role])
    image.save(data, format="JPEG")
    return data.getvalue()


def photo_url(role):
    return f"{REVIEW}/photos/{hashlib.sha256(photo(role)).hexdigest()}"


def stock(client, owner, *, zero=False, source=None, front=True, insert="Bounce House", parallel="Gold",
          player="Test Player"):
    payload = dict(
        owner_id=owner,
        card=dict(
            player_name=player, brand_name="Topps", product_name="NBA Hoops",
            season_start=2025, insert_name=insert, parallel_name=parallel, card_number="8721",
        ),
    )
    if zero:
        payload["purchase"] = dict(transacted_at="2025-01-01T00:00:00Z", price="0", currency="CNY")
    if source:
        payload["notes"] = f"购入来源：{source}"
    result = client.post("/v1/portfolio/items", json=payload)
    assert result.status_code == 201, result.text
    card = result.json()["id"]
    if front:
        name = f"{card}.jpg"
        (get_settings().resolved_upload_dir / name).write_bytes(photo("stock"))
        with psycopg.connect(os.environ["TEST_DATABASE_URL"]) as conn:
            conn.execute(
                "UPDATE collection_item SET image_front_url=%s WHERE owner_id=%s AND id=%s",
                (f"/uploads/{name}", owner, card),
            )
    return card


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


def sync(client, owner, *orders, roles=("front",), fields=()):
    archive = PurchaseArchive.configured(get_settings(), owner)
    for capture in orders:
        for line in capture["lines"]:
            urls = [f"https://images.cardhobby.com/{line['item_id']}-{i}.jpg" for i in range(len(roles))]
            line["image_urls"] = urls[:1]
            gallery = dict(source_url=line["item_url"], image_urls=urls)
            photos = [photo(role) for role in roles]
            archive.save_gallery(line, gallery, photos)
            binding = dict(contract=CONTRACT, item_id=line["item_id"], item_url=line["item_url"],
                           image_hashes=[hashlib.sha256(image).hexdigest() for image in photos])
            observations = dict(single_card="front" in roles, fields=list(fields),
                                photos=[dict(index=i, role=role) for i, role in enumerate(roles)])
            archive.write("runs", fingerprint(["product-index", archive.line_key(line)]),
                          dict(binding=binding, observations=observations, cost_authorized=False))
            assert archive.product(line) is not None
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
    sync(client, owner, *orders)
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
        assert proof["image_urls"] == [photo_url("front")]
        assert proof["original_image_urls"] == captured["lines"][0]["image_urls"]
        assert entry["card_price"] == captured["lines"][0]["unit_price"]
        assert entry["shipping"] == captured["shipping"]
        assert len(transactions(client, card)) == 1


def test_one_unit_cannot_fill_two_cards_even_via_manual_batch(client):
    owner = register(client)
    cards = [stock(client, owner) for _ in range(2)]
    sync(client, owner, receipt(1))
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
    sync(client, owner, first, second)
    assert auto(client, review(client)).json() == {"recorded": 2, "automatic": 2}
    for card, capture in [(flexible, second), (linked, first)]:
        proof = audit(client, card)["evidence"]
        assert proof["order_id"] == capture["external_order_id"]
        assert proof["allocation_method"] == "global"


def test_incomplete_identity_needs_user_selection(client):
    owner = register(client)
    card = stock(client, owner)
    capture = receipt(1)
    capture["lines"][0]["title"] = "2025 Topps NBA Hoops Test Player Gold 卡号 8721"
    sync(client, owner, capture)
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
    sync(client, owner, receipt(1), receipt(2, "17.25"))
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
    sync(client, owner, receipt(1))
    old = review(client)
    row, = old["rows"]
    assert row["item_id"] == card
    sync(client, owner, receipt(1, "20.00"))
    assert auto(client, old).status_code == 409
    assert confirm(client, old, [selection(row, row["candidates"][0])]).status_code == 409
    assert not transactions(client, card)
    assert auto(client, review(client)).json() == {"recorded": 1, "automatic": 1}
    saved = audit(client, card)
    assert saved["card_price"] == "20.00"
    assert saved["evidence"]["allocation_method"] == "unique"
    assert transactions(client, manual) == before and audit(client, manual) is None


def test_review_cannot_read_or_consume_another_owners_unit(client):
    owner = register(client)
    first = stock(client, owner)
    sync(client, owner, receipt(1))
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
    sync(client, owner, receipt(1, quantity=51))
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
    sync(client, owner, receipt(1), receipt(2, "17.25"))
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
    sync(client, owner, capture)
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
    sync(client, owner, capture)
    plan = review(client)
    first, remaining = plan["rows"]
    assert first["tier"] == "high" and remaining["tier"] == "review"
    assert first["candidates"][0]["match_method"] == "inferred"
    assert auto(client, plan).json() == {"recorded": 1, "automatic": 1}
    proof = audit(client, first["item_id"])["evidence"]
    assert proof["match_method"] == "inferred" and "缺年份" in proof["review_reason"]
    assert proof["order_paid_total"] == capture["paid_total"]
    assert sum(len(transactions(client, card)) for card in cards) == 1


def assert_cannot_record(client, card, data, option):
    row, = data["rows"]
    assert row["tier"] != "high" and row["suggested_unit_id"] is None
    assert not any(c["can_confirm"] for c in row["candidates"])
    assert auto(client, data).json() == {"recorded": 0, "automatic": 0}
    assert confirm(client, data, [selection(row, option)]).status_code == 409
    assert not transactions(client, card) and audit(client, card) is None


@pytest.mark.parametrize("front,roles", [
    (False, ("front",)),
    (True, ("advertisement",)),
    (False, ("advertisement",)),
    (True, ("unknown",)),
])
def test_image_gaps_block_automatic_and_forged_manual_selection(client, front, roles):
    owner = register(client)
    card = stock(client, owner, front=front)
    sync(client, owner, receipt(1), roles=roles)
    data = review(client)
    row, = data["rows"]
    if "front" in roles:
        candidate, = row["candidates"]
        assert candidate["comparison_status"] == "missing_stock"
    else:
        for candidate in row["candidates"]:
            assert candidate["comparison_status"] in {"missing_order", "missing_both", "unverified"}
            assert not candidate["comparison_image_url"] and not candidate["image_urls"]
    # A client can know a valid item id and evidence hash from the individual lookup.
    option, = preview(client, card)["candidates"]
    assert_cannot_record(client, card, data, option)


def test_reverse_then_ad_then_front_keep_both_sides_in_snapshot(client):
    owner = register(client)
    card = stock(client, owner)
    sync(client, owner, receipt(1), roles=("back", "advertisement", "front"))
    data = review(client)
    choice, = data["rows"][0]["candidates"]
    # Changing the empty transcript representation breaks existing repeat peer keys.
    assert choice["printed_edition"] == {"parallel": [], "card_number": []}
    assert choice["comparison_back_image_url"] == photo_url("back")
    assert choice["comparison_image_url"] == photo_url("front")
    assert client.get(photo_url("back")).content == photo("back")
    assert auto(client, data).json()["automatic"] == 1
    proof = audit(client, card)["evidence"]
    assert proof["comparison_back_status"] == "ready" and proof["comparison_back_image_url"] == photo_url("back")
    assert proof["image_urls"] == [photo_url("back"), photo_url("front")]


@pytest.mark.parametrize("lost", ["front", "back"])
def test_missing_file_does_not_erase_the_other_bound_side(client, lost):
    owner = register(client)
    card = stock(client, owner)
    sync(client, owner, receipt(1), roles=("front", "back", "advertisement"))
    first = review(client)
    archive = PurchaseArchive.configured(get_settings(), owner)
    archive.path("blobs", hashlib.sha256(photo(lost)).hexdigest()).unlink()
    data = review(client)
    assert auto(client, first).status_code == 409
    choice, = data["rows"][0]["candidates"]
    assert choice["comparison_back_image_url"] == (photo_url("back") if lost == "front" else None)
    assert choice["comparison_image_url"] == (photo_url("front") if lost == "back" else None)
    assert choice["can_confirm"] == (lost == "back")
    assert choice["photo_note"] and not transactions(client, card)


def test_conflicting_printed_back_number_is_visible_but_cannot_be_selected(client):
    owner = register(client)
    card = stock(client, owner)
    sync(client, owner, receipt(1), roles=("front", "back"), fields=(
        dict(photo=1, origin="printed", kind="card_number", value="IP-18", text="No. IP-18"),))
    data = review(client)
    row, = data["rows"]
    assert row["tier"] == "unmatched" and not row["candidates"]
    excluded, = row["excluded"]
    assert not excluded["can_confirm"] and not excluded["automatic"]
    assert "IP-18" in excluded["review_reason"] and "8721" in excluded["review_reason"]
    assert excluded["comparison_back_image_url"] == photo_url("back")
    assert_cannot_record(client, card, data, excluded)


def test_partial_gallery_cannot_erase_visible_back_conflict_or_reuse_a_lost_reading(client):
    owner = register(client)
    stock(client, owner)
    sync(client, owner, receipt(1), roles=("front", "back", "advertisement"), fields=(
        dict(photo=1, origin="printed", kind="card_number", value="IP-18", text="No. IP-18"),))
    archive = PurchaseArchive.configured(get_settings(), owner)
    archive.path("blobs", hashlib.sha256(photo("advertisement")).hexdigest()).unlink()
    row, = review(client)["rows"]
    assert not row["candidates"] and "IP-18" in row["excluded"][0]["review_reason"]
    archive.path("blobs", hashlib.sha256(photo("back")).hexdigest()).unlink()
    row, = review(client)["rows"]
    assert row["tier"] == "review" and not row.get("excluded")
    assert not row["candidates"][0]["printed_edition"]["card_number"]


def test_substituted_back_downgrades_to_manual_even_when_the_front_matches(client):
    owner = register(client)
    stock(client, owner)
    sync(client, owner, receipt(1), roles=("front", "back"))
    assert review(client)["rows"][0]["tier"] == "high"
    archive = PurchaseArchive.configured(get_settings(), owner)
    archive.path("blobs", hashlib.sha256(photo("back")).hexdigest()).write_bytes(photo("unknown"))
    row, = review(client)["rows"]
    assert row["tier"] == "review" and row["candidates"][0]["can_confirm"]
    assert row["candidates"][0]["comparison_back_image_url"] is None


def test_first_advertisement_is_skipped_in_favor_of_bound_second_photo(client):
    owner = register(client)
    card = stock(client, owner)
    capture = receipt(1)
    sync(client, owner, capture, roles=("advertisement", "front"))
    data = review(client)
    row, = data["rows"]
    candidate, = row["candidates"]
    url = photo_url("front")
    assert candidate["comparison_status"] == "ready"
    assert candidate["comparison_image_url"] == url
    assert candidate["image_urls"] == [url]
    response = client.get(url)
    assert response.status_code == 200 and response.content == photo("front")
    assert auto(client, data).json() == {"recorded": 1, "automatic": 1}
    proof = audit(client, card)["evidence"]
    assert proof["image_urls"] == [url]
    line = capture["lines"][0]
    gallery, _ = PurchaseArchive.configured(get_settings(), owner).gallery(line)
    assert proof["original_image_urls"] == gallery["image_urls"][1:]
    assert client.get(url).content == photo("front")
    client.cookies.clear()
    register(client)
    assert client.get(url).status_code == 404


def test_same_player_without_product_and_insert_proof_does_not_enter_review(client):
    owner = register(client)
    card = stock(client, owner, insert=None)
    capture = receipt(1)
    capture["lines"][0]["title"] = "2025 Topps Test Player Gold Bounce House"
    sync(client, owner, capture)
    option, = preview(client, card)["candidates"]
    assert {"产品", "库存未确认 Insert"} <= set(option["missing"])
    data = review(client)
    row, = data["rows"]
    assert row["tier"] == "unmatched" and not row["candidates"]
    assert_cannot_record(client, card, data, option)


@pytest.mark.parametrize("lost", ["stock", "order"])
def test_deleted_original_invalidates_preview_and_rejects_replayed_unit(client, lost):
    owner = register(client)
    card = stock(client, owner)
    sync(client, owner, receipt(1))
    data = review(client)
    row, = data["rows"]
    option, = row["candidates"]
    assert row["tier"] == "high" and option["comparison_status"] == "ready"
    if lost == "stock":
        original = get_settings().resolved_upload_dir / f"{card}.jpg"
    else:
        archive = PurchaseArchive.configured(get_settings(), owner)
        original = archive.path("blobs", hashlib.sha256(photo("front")).hexdigest())
    original.unlink()
    assert auto(client, data).status_code == 409
    assert confirm(client, data, [selection(row, option)]).status_code == 409
    current = review(client)
    assert data["revision"] != current["revision"]
    assert_cannot_record(client, card, current, option)


def test_wrong_front_blocks_a_perfect_title_even_with_working_photo_urls(client):
    owner = register(client)
    card = stock(client, owner)
    sync(client, owner, receipt(1))
    first = review(client)
    option, = first["rows"][0]["candidates"]
    assert first["rows"][0]["tier"] == "high"
    # The title and order gallery are unchanged. The inventory image is now
    # a different valid JPEG, so neither a cached pick nor a new one may pass.
    (get_settings().resolved_upload_dir / f"{card}.jpg").write_bytes(photo("advertisement"))
    assert auto(client, first).status_code == 409
    current = review(client)
    assert current["rows"][0]["candidates"] == []
    assert_cannot_record(client, card, current, option)


def two_listings():
    capture = receipt(1, "2.00")
    capture["lines"].append(receipt(2, "5.00")["lines"][0])
    capture["displayed_total"] = capture["paid_total"] = "8.00"
    for i, line in enumerate(capture["lines"], 35):
        line["title"] = f"2025 Topps NBA Hoops Test Player Base 三色折射/瑕疵见详图/123寄售/{i}"
    return capture


def test_repeated_parallel_in_one_order_auto_records_one_real_unit_and_its_fee(client):
    owner = register(client)
    card = stock(client, owner, insert=None, parallel=None)
    capture = two_listings()
    sync(client, owner, capture)
    data = review(client)
    row, = data["rows"]
    assert row["tier"] == "high", [(o["reasons"], o["missing"]) for o in row["candidates"]]
    assert review(client) == data
    assert auto(client, data).json() == {"recorded": 1, "automatic": 1}
    saved = audit(client, card)
    evidence = saved["evidence"]
    assert saved["confirmation"] == "automatic"
    assert evidence["unit_id"] == row["suggested_unit_id"]
    assert evidence["repeat_count"] == 2 and evidence["comparison_image_url"] == photo_url("front")
    assert evidence["card_price"] == {"920001": "2.00", "920002": "5.00"}[evidence["item_id"]]
    assert evidence["shipping"] == "0.50" and len(transactions(client, card)) == 1
    assert auto(client, data).status_code == 409


@pytest.mark.parametrize("refresh", [False, True])
def test_completed_search_records_target_repeat_only(client, monkeypatch, refresh):
    from card_platform.purchase_cost_service import PurchaseCostService

    async def no_remote_images(*args, **kwargs):
        pytest.fail("The bound repeat group should use the existing local gallery")

    monkeypatch.setattr(PurchaseCostService, "observe_purchase_field", no_remote_images)
    owner = register(client)
    target = stock(client, owner, insert=None, parallel=None)
    other = stock(client, owner, player="Other Player")
    capture = two_listings()
    unrelated = receipt(3)
    unrelated["lines"][0]["title"] = unrelated["lines"][0]["title"].replace("Test Player", "Other Player")
    sync(client, owner, capture, unrelated)
    before = review(client)
    assert len(before["rows"]) == 2 and all(row["tier"] == "high" for row in before["rows"])
    target_row = next(row for row in before["rows"] if row["item_id"] == target)
    response = client.post(f"/v1/purchase-cost/items/{target}/search-result",
                           json={"orders": [capture], "complete": True, "refresh": refresh})
    result = response.json()
    assert result["status"] == "recorded", result.get("reason")
    assert result["trace"]["commit"]["written"]
    assert result["recorded"]["unit_id"] == target_row["suggested_unit_id"]
    assert audit(client, target)["evidence"]["repeat_count"] == 2
    assert len(transactions(client, target)) == 1 and not transactions(client, other)


def test_additional_plausible_different_edition_blocks_repeat_inference(client):
    owner = register(client)
    stock(client, owner, insert=None, parallel=None)
    sync(client, owner, two_listings(), receipt(3))
    data = review(client)
    assert data["rows"][0]["tier"] == "review"
    assert auto(client, data).json() == {"recorded": 0, "automatic": 0}


def test_synced_job_writes_a_single_repeated_purchase_with_real_evidence(client):
    import asyncio
    from uuid import uuid4

    from test_purchase_cost_postgres import process_steps

    owner = register(client)
    target = stock(client, owner, insert=None, parallel=None)
    sync(client, owner, two_listings())
    job = client.post("/v1/purchase-cost/jobs", json=dict(
        target=1, scan_limit=10, request_key=str(uuid4()), source_mode="synced"))
    assert job.status_code == 200
    asyncio.run(process_steps(1))
    status = client.get("/v1/purchase-cost/jobs/" + job.json()["id"]).json()
    assert status["status"] == "completed" and status["succeeded"] == 1
    assert audit(client, target)["evidence"]["repeat_count"] == 2


@pytest.mark.parametrize("blocked", ["old_receipt", "existing_zero", "incomplete"])
def test_repeat_does_not_write_on_existing_cost_or_stale_or_incomplete_search(client, blocked):
    owner = register(client)
    target = stock(client, owner, insert=None, parallel=None, zero=blocked == "existing_zero")
    capture = two_listings()
    sync(client, owner, capture)
    before = transactions(client, target)
    if blocked == "old_receipt":
        capture["fetched_at"] = "2025-09-01T00:00:00Z"
    response = client.post(f"/v1/purchase-cost/items/{target}/search-result",
                           json={"orders": [capture], "complete": blocked != "incomplete", "refresh": True})
    assert response.status_code == 200 and not response.json()["trace"]["commit"]["written"]
    assert transactions(client, target) == before
    assert audit(client, target) is None


def test_separate_lookups_use_both_units_without_reusing_the_first(client, monkeypatch):
    from card_platform.purchase_cost_service import PurchaseCostService

    async def no_external(*args, **kwargs):
        raise AssertionError("Existing photo bindings should cover both purchases")

    monkeypatch.setattr(PurchaseCostService, "observe_purchase_field", no_external)
    owner = register(client)
    cards = [stock(client, owner, insert=None, parallel=None) for _ in range(2)]
    capture = two_listings()
    sync(client, owner, capture)
    for item in cards:
        response = client.post(f"/v1/purchase-cost/items/{item}/search-result",
                               json={"orders": [capture], "complete": True})
        assert response.json()["status"] == "recorded"
    saved = [audit(client, card) for card in cards]
    assert {row["card_price"] for row in saved} == {"2.00", "5.00"}
    assert len({row["unit_id"] for row in saved}) == 2
    extra = stock(client, owner, insert=None, parallel=None)
    assert review(client)["rows"][0]["tier"] == "unmatched"
    assert not transactions(client, extra)


@pytest.mark.parametrize("kind,values", [("card_number", ["8721", "8722"]), ("parallel", ["Ice", "Gold"])])
def test_conflicting_printed_fields_veto_repeated_seller_titles(client, kind, values):
    owner = register(client)
    stock(client, owner, insert=None, parallel=None)
    capture = two_listings()
    sync(client, owner, capture)
    archive = PurchaseArchive.configured(get_settings(), owner)
    for line, value in zip(capture["lines"], values):
        key = fingerprint(["product-index", archive.line_key(line)])
        product = archive.read("runs", key)
        product["observations"]["fields"] = [
            dict(photo=0, origin="printed", kind=kind, value=value, text=value),
        ]
        archive.write("runs", key, product)
        assert archive.product(line)
    assert review(client)["rows"][0]["tier"] == "review"
