"""Private owner-scoped purchase evidence. Never served by the uploads route."""
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     default=str).encode()).hexdigest()


def validate_gallery_binding(line, gallery, image_count):
    from card_platform.ingestion.cardhobby_public_item import canonical_public_item_url
    from card_platform.purchase_cost_images import MAX_PHOTOS, image_url_allowed

    source = canonical_public_item_url(line.get('item_url'))
    primary_urls = line.get('image_urls')
    urls = gallery.get('image_urls') if isinstance(gallery, dict) else None
    if (not source or not line.get('item_id') or not isinstance(primary_urls, list)
            or not primary_urls or not isinstance(urls, list)
            or not 1 <= len(urls) <= MAX_PHOTOS or len(urls) != image_count
            or any(not image_url_allowed(url) for url in urls)
            or primary_urls[0] not in urls or gallery.get('source_url') != source
            or gallery.get('primary_image_url', primary_urls[0]) != primary_urls[0]):
        raise ValueError('unbound purchase gallery')


class PurchaseArchive:
    CONTRACT = 'purchase-private-archive-v1'
    FRESH_SECONDS = 86400

    def __init__(self, root, owner):
        self.root = Path(root).resolve() / str(UUID(str(owner)))
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)

    @classmethod
    def configured(cls, settings, owner):
        root = (Path(settings.purchase_cost_archive_dir).expanduser().resolve()
                if settings.purchase_cost_archive_dir
                else settings.resolved_upload_dir.parent / 'purchase-cost-archive')
        if root == settings.resolved_upload_dir or settings.resolved_upload_dir in root.parents:
            raise ValueError('private purchase archive must be outside uploads')
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        return cls(root, owner)

    def path(self, kind, key):
        if kind not in {'state', 'orders', 'galleries', 'products', 'pairs', 'blobs', 'runs'} or not re.fullmatch('[a-f0-9]{64}', key):
            raise ValueError('invalid private archive key')
        directory = self.root / kind
        if directory.is_symlink():
            raise ValueError('invalid private archive directory')
        directory.mkdir(mode=0o700, exist_ok=True)
        return directory / key

    def _atomic(self, path, data):
        fd, name = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)

    def write(self, kind, key, value):
        body = dict(contract=self.CONTRACT, saved_at=datetime.now(timezone.utc).isoformat(), value=value)
        self._atomic(self.path(kind, key), json.dumps(body, ensure_ascii=False, default=str).encode())

    def read(self, kind, key, *, max_age=None, now=None):
        path = self.path(kind, key)
        try:
            if path.is_symlink() or path.stat().st_size > 16_000_000:
                return None
            body = json.loads(path.read_text())
            age = ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(body['saved_at'])).total_seconds()
            if body['contract'] != self.CONTRACT or age < 0 or (max_age is not None and age > max_age):
                return None
            return body['value']
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def state(self):
        return self.read('state', '0'*64) or dict(complete=False, next_cursor=None, pages=0, order_keys=[], seen=[])

    def has_history(self):
        path = self.path('state', '0'*64)
        return path.exists() or path.is_symlink()

    def capture_age(self, *, now=None):
        try:
            captured = datetime.fromisoformat(self.state()['captured_at'])
            return ((now or datetime.now(timezone.utc))-captured).total_seconds()
        except (ValueError, KeyError, TypeError):
            return None

    def fresh(self, *, now=None):
        age = self.capture_age(now=now)
        return age is not None and 0 <= age <= self.FRESH_SECONDS

    def reset(self):
        # Original captures and original blobs are retained; only coverage resets.
        self.write('state', '0'*64, dict(complete=False, next_cursor=None, pages=0, order_keys=[], seen=[]))

    def save_page(self, page, cursor):
        from card_platform.purchase_cost import OrderCapture
        state = self.state()
        account = page['account_key']
        if not re.fullmatch('[a-f0-9]{64}', account):
            raise ValueError('invalid account binding')
        if state['pages'] and (state.get('account_key') != account or state['next_cursor'] != cursor or state['complete']):
            raise ValueError('history account or cursor changed; restart sync')
        following = page['next_cursor']
        seen = [*state['seen'], cursor or 'start']
        if following and following in seen:
            raise ValueError('history pagination repeated')
        if page['complete'] is not (following is None):
            raise ValueError('history coverage inconsistent')
        captures = [OrderCapture.model_validate(row) for row in page['orders']]
        keys = set(state['order_keys'])
        incoming = [fingerprint([account, capture.external_order_id]) for capture in captures]
        if len(incoming) != len(set(incoming)) or keys.intersection(incoming):
            raise ValueError('history order repeated across pages; restart after pagination drift')
        for capture in captures:
            key = fingerprint([account, capture.external_order_id])
            self.write('orders', key, capture.model_dump(mode='json'))
            keys.add(key)
        self.write('state', '0'*64, dict(account_key=account, pages=state['pages']+1,
                   next_cursor=following, complete=page['complete'], order_keys=sorted(keys),
                   seen=seen, captured_at=state.get('captured_at') or datetime.now(timezone.utc).isoformat()))
        return self.state()

    def orders(self, account_key=None, *, now=None, require_fresh=True):
        state = self.state()
        if not state['complete'] or (account_key is not None and state.get('account_key') != account_key):
            return None
        age = self.capture_age(now=now)
        if age is None or (require_fresh and not 0 <= age <= self.FRESH_SECONDS):
            return None
        orders = [self.read('orders', key) for key in state['order_keys']]
        return None if any(row is None for row in orders) else orders

    @staticmethod
    def line_key(line):
        return fingerprint({key: line.get(key) for key in ('item_id', 'item_url', 'image_urls')})

    def save_gallery(self, line, gallery, images):
        from card_platform.purchase_cost_images import validate_photo

        validate_gallery_binding(line, gallery, len(images))
        hashes = []
        for image in images:
            validate_photo(image)
            key = hashlib.sha256(image).hexdigest()
            self._atomic(self.path('blobs', key), image)
            hashes.append(key)
        self.write('galleries', self.line_key(line), dict(gallery=gallery, image_hashes=hashes))

    def gallery(self, line):
        try:
            gallery, hashes = self._gallery_metadata(line, self.FRESH_SECONDS)
            return gallery, self._gallery_images(hashes, verify_images=True)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def review_gallery(self, line):
        """Keep original indices even when one of the cached files disappeared."""
        try:
            return self._gallery_metadata(line, self.FRESH_SECONDS)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    async def restore_gallery(self, line, download):
        """Repair only missing originals. Never replace or renew the gallery binding."""
        from card_platform.purchase_cost_images import validate_photo

        source = self.review_gallery(line)
        if source is None:
            return None
        gallery, hashes = source
        images, repairs = {}, {}
        for key, url in zip(hashes, gallery['image_urls'], strict=True):
            if key in images:
                continue
            try:
                images[key], = self._gallery_images([key], verify_images=True)
            except (FileNotFoundError, ValueError):
                data = await download(url)
                if hashlib.sha256(data).hexdigest() != key:
                    raise ValueError('invalid purchase image hash')
                validate_photo(data)
                images[key] = repairs[key] = data
        # A failed request, changed listing or expired gallery cannot publish a partial repair.
        if self.review_gallery(line) != source:
            raise ValueError('purchase gallery changed during repair')
        for key, data in repairs.items():
            self._atomic(self.path('blobs', key), data)
        return gallery, [images[key] for key in hashes]

    def _gallery_metadata(self, line, max_age):
        row = self.read('galleries', self.line_key(line), max_age=max_age)
        if not isinstance(row, dict):
            raise ValueError('missing purchase gallery')
        gallery, hashes = row['gallery'], row['image_hashes']
        if not isinstance(hashes, list) or not all(
            isinstance(key, str) and re.fullmatch('[a-f0-9]{64}', key) for key in hashes
        ):
            raise ValueError('invalid purchase image hashes')
        validate_gallery_binding(line, gallery, len(hashes))
        return gallery, hashes

    def _gallery_images(self, hashes, *, verify_images):
        from card_platform.purchase_cost_images import MAX_BYTES, validate_photo

        images = []
        for key in hashes:
            path = self.path('blobs', key)
            if path.is_symlink() or not 0 < path.stat().st_size <= MAX_BYTES:
                raise ValueError('invalid purchase image')
            if verify_images:
                image = path.read_bytes()
                if hashlib.sha256(image).hexdigest() != key:
                    raise ValueError('invalid purchase image hash')
                validate_photo(image)
                images.append(image)
        return images

    def product(self, line, *, verify_images=True, expected_gallery=None):
        return self._product(line, max_age=self.FRESH_SECONDS, verify_images=verify_images,
                             expected_gallery=expected_gallery)

    def review_product(self, line, gallery):
        """For review only. Verify the specific original before using any observations."""
        if not isinstance(gallery, dict):
            return None
        return self._product(line, max_age=self.FRESH_SECONDS, verify_images=False,
                             expected_gallery=gallery, metadata_only=True)

    def has_product_index(self, line):
        path = self.path('runs', fingerprint(['product-index', self.line_key(line)]))
        return path.exists() or path.is_symlink()

    def product_for_refresh(self, line):
        """Return historical evidence only for deciding whether to refresh its listing."""
        return self._product(line, max_age=None, verify_images=True, expected_gallery=None)

    def _product(self, line, *, max_age, verify_images, expected_gallery, metadata_only=False):
        from card_platform.purchase_cost_catalog import CONTRACT, validate_product

        try:
            row = self.read('runs', fingerprint(['product-index', self.line_key(line)]))
            if not isinstance(row, dict) or row.get('cost_authorized') is not False:
                return None
            gallery, hashes = self._gallery_metadata(line, max_age)
            binding = row['binding']
            if ((expected_gallery is not None and gallery != expected_gallery)
                    or binding['contract'] != CONTRACT or binding['item_id'] != line['item_id']
                    or binding['item_url'] != line['item_url']
                    or binding['image_hashes'] != hashes):
                return None
            observations = validate_product(row['observations'], len(hashes))
            if metadata_only:
                if row.get('requires_paid_receipt'):
                    return None
                return dict(binding=binding, cost_authorized=False,
                            observations=observations.model_dump(mode='json'))
            self._gallery_images(hashes, verify_images=verify_images)
            return {**row, 'observations':observations.model_dump(mode='json')}
        except (OSError, ValueError, KeyError, TypeError):
            return None
