"""Private archive behavior, independent of real credentials and accounts."""
import hashlib
import importlib.util
from datetime import datetime, timedelta, timezone
from io import BytesIO
from uuid import uuid4

import pytest
from PIL import Image


def archive(tmp_path, owner=None):
    assert importlib.util.find_spec('card_platform.purchase_cost_archive'), 'missing durable archive'
    from card_platform.purchase_cost_archive import PurchaseArchive
    return PurchaseArchive(tmp_path, owner or uuid4())


def picture(color='white'):
    out = BytesIO()
    Image.new('RGB', (32, 32), color).save(out, format='PNG')
    return out.getvalue()


def line():
    return {'item_id': '123', 'item_url': 'https://cardhobby.com.cn/market/item/456',
            'title': 'Fixture', 'image_urls': ['https://images.cardhobby.com/a.png']}


def test_page_checkpoint_survives_restart_but_partial_is_not_complete(tmp_path):
    owner = uuid4()
    a = archive(tmp_path, owner)
    a.save_page({'account_key': 'a'*64, 'orders': [], 'next_cursor': 'page2', 'complete': False}, None)
    b = archive(tmp_path, owner)
    assert b.state()['next_cursor'] == 'page2'
    assert b.orders('a'*64) is None
    b.save_page({'account_key': 'a'*64, 'orders': [], 'next_cursor': None, 'complete': True}, 'page2')
    assert archive(tmp_path, owner).orders('a'*64) == []


def test_account_change_and_duplicate_cursor_cannot_mix_or_complete(tmp_path):
    a = archive(tmp_path)
    a.save_page({'account_key': 'a'*64, 'orders': [], 'next_cursor': 'page2', 'complete': False}, None)
    with pytest.raises(ValueError):
        a.save_page({'account_key': 'b'*64, 'orders': [], 'next_cursor': None, 'complete': True}, 'page2')
    with pytest.raises(ValueError):
        a.save_page({'account_key': 'a'*64, 'orders': [], 'next_cursor': 'page2', 'complete': False}, 'page2')
    assert a.state()['complete'] is False


def test_order_repeated_on_different_pages_signals_drift_not_complete_history(tmp_path):
    from test_purchase_cost_postgres import order
    a = archive(tmp_path)
    a.save_page({'account_key':'a'*64,'orders':[order()], 'next_cursor':'page2','complete':False},None)
    with pytest.raises(ValueError, match='repeated'):
        a.save_page({'account_key':'a'*64,'orders':[order()], 'next_cursor':None,'complete':True},'page2')
    assert a.state()['complete'] is False


def test_owner_isolation_and_old_snapshot_never_claims_fresh_complete(tmp_path):
    a, b = archive(tmp_path), archive(tmp_path)
    a.save_page({'account_key': 'a'*64, 'orders': [], 'next_cursor': None, 'complete': True}, None)
    assert b.orders('a'*64) is None
    assert a.orders('b'*64) is None
    future = datetime.now(timezone.utc) + timedelta(days=2)
    assert a.orders('a'*64, now=future) is None


def test_gallery_bytes_are_private_verified_and_bound_to_exact_listing(tmp_path):
    a = archive(tmp_path)
    gallery = {'image_urls': line()['image_urls'], 'source_url': line()['item_url']}
    a.save_gallery(line(), gallery, [picture()])
    assert a.gallery(line())[1] == [picture()]
    other = {**line(), 'item_url': 'https://cardhobby.com.cn/market/item/999'}
    assert a.gallery(other) is None
    assert all(p.stat().st_mode & 0o077 == 0 for p in a.root.rglob('*'))
    blob = next((a.root/'blobs').glob('*'))
    blob.write_bytes(b'corrupted')
    assert a.gallery(line()) is None


def test_unsafe_image_and_oversize_gallery_never_become_cached_evidence(tmp_path):
    a = archive(tmp_path)
    for urls in [['https://evil.test/a.png'], line()['image_urls']*7]:
        with pytest.raises(ValueError):
            a.save_gallery(line(), {'image_urls': urls, 'source_url': line()['item_url']}, [picture()]*len(urls))
    assert a.gallery(line()) is None


def test_pair_observation_is_atomic_private_and_cannot_cross_owner(tmp_path):
    a, b = archive(tmp_path), archive(tmp_path)
    a.write('pairs', 'a'*64, {'verdict': 'same'})
    assert a.read('pairs', 'a'*64)['verdict'] == 'same'
    assert b.read('pairs', 'a'*64) is None
    with pytest.raises(ValueError):
        a.write('pairs', '../outside', {})


def test_configured_private_root_cannot_be_served_as_an_uploaded_image(tmp_path):
    from card_platform.config import Settings
    from card_platform.purchase_cost_archive import PurchaseArchive
    settings = Settings(upload_dir=str(tmp_path/'uploads'),
                        purchase_cost_archive_dir=str(tmp_path/'uploads'/'private'))
    with pytest.raises(ValueError, match='uploads'):
        PurchaseArchive.configured(settings, uuid4())


def test_resumed_pages_keep_oldest_capture_time_and_cannot_renew_old_orders(monkeypatch, tmp_path):
    from card_platform import purchase_cost_archive as module

    class Clock(datetime):
        current = datetime(2026, 10, 17, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(module, 'datetime', Clock)
    a = archive(tmp_path)
    first = a.save_page(dict(account_key='a'*64, orders=[], next_cursor='page2', complete=False), None)
    Clock.current += timedelta(days=2)
    finished = a.save_page(dict(account_key='a'*64, orders=[], next_cursor=None, complete=True), 'page2')
    assert finished['captured_at'] == first['captured_at']
    assert a.orders('a'*64) is None
    assert a.orders('a'*64, require_fresh=False) == []


@pytest.fixture
def gallery_repair(monkeypatch, tmp_path):
    import httpx
    from card_platform.config import Settings
    from card_platform.purchase_cost_archive import fingerprint
    from card_platform.purchase_cost_catalog import CONTRACT
    from card_platform.purchase_cost_images import PurchaseImageObserver

    settings = Settings(upload_dir=str(tmp_path/'uploads'), vision_api_key='',
                        purchase_cost_archive_dir=str(tmp_path/'history'))
    observer = PurchaseImageObserver(settings)
    a = observer.archive = archive(tmp_path/'history')
    urls = [f'https://images.cardhobby.com/{name}.png' for name in ('a', 'b', 'c')]
    gallery = dict(image_urls=urls, source_url=line()['item_url'])
    images = [picture(color) for color in ('orange', 'blue', 'gray')]
    a.save_gallery(line(), gallery, images)
    blobs = [a.path('blobs', hashlib.sha256(image).hexdigest()) for image in images]
    product = dict(
        binding=dict(contract=CONTRACT, item_id=line()['item_id'], item_url=line()['item_url'],
                     image_hashes=[p.name for p in blobs]),
        observations=dict(single_card=True, fields=[
            dict(kind='card_number', value='24', text='24', origin='printed', photo=2)],
            photos=[dict(index=i, role=r) for i, r in enumerate(('advertisement', 'front', 'back'))]),
        raw_response='private transcript', cost_authorized=False,
    )
    a.write('runs', fingerprint(['product-index', a.line_key(line())]), product)
    requests = []
    responses = dict(zip(urls, images, strict=True))

    def handle(request):
        url = str(request.url)
        requests.append(url)
        assert url in responses, 'an existing binding must not trigger a new listing lookup'
        return httpx.Response(200, content=responses[url])

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client(
        transport=httpx.MockTransport(handle), **kwargs))
    return observer, gallery, images, blobs, requests, responses


@pytest.mark.asyncio
async def test_missing_original_reuses_gallery_timestamp_order_and_product_roles(gallery_repair):
    from card_platform.purchase_cost_archive import fingerprint
    from card_platform.purchase_cost_catalog import prepare_product_index

    observer, gallery, images, blobs, requests, _ = gallery_repair
    a = observer.archive
    gallery_file = a.path('galleries', a.line_key(line()))
    before = gallery_file.read_bytes()
    product = a.product(line())
    blobs[1].unlink()
    assert a.product(line()) is None
    metadata = a.review_product(line(), gallery)
    assert metadata['observations']['photos'] == product['observations']['photos']
    assert 'raw_response' not in metadata and metadata['cost_authorized'] is False
    assert metadata['observations']['fields'][0]['photo'] == 2
    assert a.review_product(line(), {**gallery, 'image_urls': gallery['image_urls'][::-1]}) is None
    group, photos = await observer.gallery_bytes(line())
    assert (group, photos) == (gallery, images)
    assert await prepare_product_index(a, observer, line(), group, photos) == product
    assert await observer.gallery_bytes(line()) == (gallery, images)
    assert requests == [gallery['image_urls'][1]]
    assert gallery_file.read_bytes() == before
    assert blobs[1].stat().st_mode & 0o077 == 0
    a.write('runs', fingerprint(['product-index', a.line_key(line())]),
            dict(product, requires_paid_receipt=True))
    assert a.review_product(line(), gallery) is None
    assert a.product(line())['requires_paid_receipt']


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', ['expired', 'cdn', 'source', 'hash'])
async def test_repair_and_display_require_a_fresh_unaltered_binding(gallery_repair, invalid):
    import json

    observer, _, _, blobs, _, _ = gallery_repair
    a = observer.archive
    blobs[2].unlink()
    path = a.path('galleries', a.line_key(line()))
    body = json.loads(path.read_text())
    if invalid == 'expired':
        body['saved_at'] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    elif invalid == 'cdn':
        body['value']['gallery']['image_urls'][2] = 'https://images.cardhobby.com.invalid/b.png'
    elif invalid == 'source':
        body['value']['gallery']['source_url'] = 'https://cardhobby.com.cn/market/item/999'
    else:
        body['value']['image_hashes'][2] = '../outside'
    path.write_text(json.dumps(body))
    assert a.review_product(line(), body['value']['gallery']) is None
    assert await a.restore_gallery(line(), lambda _: pytest.fail('invalid binding')) is None
    assert not blobs[2].exists()


@pytest.mark.asyncio
async def test_wrong_second_original_does_not_publish_partial_repair(gallery_repair):
    observer, gallery, _, blobs, requests, responses = gallery_repair
    a = observer.archive
    before = a.review_gallery(line())
    blobs[1].unlink()
    blobs[2].unlink()
    responses[gallery['image_urls'][2]] = picture('red')
    with pytest.raises(ValueError, match='hash'):
        await observer.gallery_bytes(line())
    assert requests == gallery['image_urls'][1:]
    assert not blobs[1].exists() and not blobs[2].exists()
    assert a.review_gallery(line()) == before


@pytest.mark.asyncio
async def test_repair_respects_budget_and_concurrent_gallery_replacement(gallery_repair, monkeypatch):
    from card_platform import purchase_cost_images as module

    observer, gallery, _, blobs, requests, _ = gallery_repair
    blobs[1].unlink()
    observer.remaining = 0
    with pytest.raises(module.ObservationPending):
        await observer.gallery_bytes(line())
    assert not requests
    replacement = [picture('green')] * 3
    original = module.read_bounded

    async def replace_while_fetching(client, url, **kwargs):
        data = await original(client, url, **kwargs)
        observer.archive.save_gallery(line(), gallery, replacement)
        return data

    monkeypatch.setattr(module, 'read_bounded', replace_while_fetching)
    observer.remaining = 1
    with pytest.raises(ValueError, match='gallery'):
        await observer.gallery_bytes(line())
    assert observer.archive.gallery(line()) == (gallery, replacement)
    assert not blobs[1].exists()
