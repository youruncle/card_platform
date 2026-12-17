"""An ordinal for a single listing is not a declared number of physical cards."""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from test_purchase_collect_shipping import capture
from test_purchase_cost import base_card, title_line

from card_platform.purchase_cost import (
    allocate_shipping,
    evidence_hash,
    is_bundle_title,
    order_errors,
    score_match,
)
from card_platform.purchase_cost_shipping import apply_collect_shipping_policy

SINGLE = ("第二张", "第三张", "第四张", "第十二张", "第2张", "第 12 张")
GROUP = (
    "两张", "2张", "12张", "前三张", "合售", "第二张另两张打包", "第2张共2张",
    "第二张/第三张", "第2张 第3张", "两张 第二张", "一套 第2张",
)


@pytest.mark.parametrize("suffix", SINGLE + GROUP)
def test_listing_and_identity_score_agree_on_physical_groups(suffix):
    title = f"2025 Topps NBA Hoops Test Player Base {suffix}"
    score = score_match(base_card(), title_line(title))
    grouped = suffix in GROUP
    assert is_bundle_title(title) is grouped
    assert any("多卡打包" in msg for msg in score["conflicts"]) == grouped
    if grouped:
        assert not score["automatic"]


def collect(suffix):
    order = capture(shipping=None, shipping_basis="order", shipping_card_counts={})
    order.lines[1].title = f"Fixture {suffix}"
    return order


async def policy(order):
    conn = AsyncMock()
    conn.execute.return_value.fetchone.side_effect = [
        {"collect_shipping_default": Decimal("10.01")}, None,
    ]
    result, = await apply_collect_shipping_policy(conn, "fixture", [order])
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", SINGLE)
async def test_ordinal_does_not_block_shipping_for_other_lines(suffix):
    raw = collect(suffix)
    order = await policy(raw)
    assert order.shipping_card_counts == {"1": 1, "2": 1}
    assert order_errors(order) == []
    assert order.shipping_basis == "owner_default" and order.paid_total == Decimal("30")
    units = allocate_shipping(order)
    assert [u["shipping"] for u in units] == [Decimal("5.01"), Decimal("5.00")]
    assert units[1]["title"] == f"Fixture {suffix}"
    assert raw.shipping_card_counts == {} and raw.shipping is None


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", GROUP)
async def test_unknown_group_count_keeps_entire_collect_order_pending(suffix):
    order = await policy(collect(suffix))
    assert order.shipping_card_counts == {"1": 1}
    assert any("实物卡张数" in msg for msg in order_errors(order))
    assert allocate_shipping(order) == []


@pytest.mark.asyncio
async def test_explicit_physical_count_takes_precedence_over_ordinal():
    raw = collect("第三张")
    raw.shipping_card_counts["2"] = 2
    order = await policy(raw)
    assert order.shipping_card_counts == {"1": 1, "2": 2}
    assert order_errors(order) == []
    assert [u["shipping"] for u in allocate_shipping(order)] == [Decimal("3.34"), Decimal("6.67")]


@pytest.mark.asyncio
async def test_prepaid_receipt_keeps_quantity_amount_and_raw_title():
    raw = capture(shipping_method="prepaid", shipping_basis="order", shipping_card_counts={},
                  paid_total="50.01", displayed_total="50.01", shipping="10.01")
    raw.lines[0].quantity = 2
    raw.lines[1].title = "Fixture 第 12 张"
    original = evidence_hash(raw)
    conn = AsyncMock()
    order, = await apply_collect_shipping_policy(conn, "fixture", [raw])
    conn.execute.assert_not_awaited()
    assert evidence_hash(order) == original and order_errors(order) == []
    units = allocate_shipping(order)
    assert [u["shipping"] for u in units] == [Decimal("3.34"), Decimal("3.34"), Decimal("3.33")]
    assert units[-1]["title"] == "Fixture 第 12 张"
    assert sum(u["unit_price"] + u["shipping"] for u in units) == order.paid_total
