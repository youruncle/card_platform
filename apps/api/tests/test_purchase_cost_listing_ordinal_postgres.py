"""Preserve known physical counts when a seller uses a listing ordinal."""
import asyncio
import os

import pytest
from psycopg import AsyncConnection
from test_purchase_cost_postgres import client as _client, item, order, preview, register

client = _client
pytestmark = pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="requires isolated PostgreSQL")


@pytest.mark.parametrize("count", [None, 2])
def test_collect_listing_ordinal_does_not_override_known_physical_count(client, count):
    owner = register(client)
    card = item(client, owner)

    async def policy():
        async with await AsyncConnection.connect(os.environ['TEST_DATABASE_URL']) as conn:
            await conn.execute('INSERT INTO cardhobby_account(owner_id,collect_shipping_default) VALUES(%s,18)', (owner,))

    asyncio.run(policy())
    payload = order()
    payload['lines'][0]['title'] += ' 第三张'
    payload.update(shipping=None, shipping_method='sf_collect', displayed_total='10.00', paid_total='10.00')
    if count:
        payload['shipping_card_counts'] = {payload['lines'][0]['item_id']: count}
    synced = client.post('/v1/purchase-cost/sync', json={'orders':[payload]})
    assert synced.status_code == 200 and not synced.json()['orders'][0]['errors']
    result = preview(client, card)
    if count:
        assert not result['candidates']
        assert any('多卡' in reason for r in result['rejected'] for reason in r['reasons'])
    else:
        choice, = result['candidates']
        assert choice['title'].endswith(' 第三张')
        assert choice['shipping_basis'] == 'owner_default' and choice['shipping'] == '18.00'
        assert choice['card_price'] == '10.00' and choice['total_cost'] == '28.00'
