"""Bind review pictures to the owner, receipt, gallery order and original bytes."""
from functools import lru_cache
from hashlib import sha256
from io import BytesIO

import cv2
import numpy as np
from PIL import Image

from card_platform.image_geometry import geometric_alignment
from card_platform.purchase_cost_images import (
    MAX_BYTES, digest, observation_binding, printed_key, validate_photo,
)


def photo_bytes(path, expected=None, *, max_bytes=MAX_BYTES):
    """Reject invalid originals, including a file replaced after observation."""
    try:
        if path.is_symlink() or not 0 < path.stat().st_size <= max_bytes:
            return None
        content = path.read_bytes()
        if expected and sha256(content).hexdigest() != expected:
            return None
        validate_photo(content, max_bytes=max_bytes)
        with Image.open(BytesIO(content)) as image:
            media = Image.MIME.get(image.format)
            if media not in {'image/jpeg', 'image/png', 'image/webp'}:
                return None
            image.load()
        return content, media
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def _features(path, expected):
    # Load only the bounded originals already decoded and verified by this review.
    try:
        if path.is_symlink() or path.stat().st_size > MAX_BYTES:
            return None
        content = path.read_bytes()
    except OSError:
        return None
    if sha256(content).hexdigest() != expected:
        return None
    gray = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return None
    scale = min(1, 960 / max(gray.shape))
    if scale < 1:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    points, descriptors = cv2.SIFT_create(nfeatures=1400).detectAndCompute(gray, None)
    return points, descriptors, gray.shape, gray


def _central_edges(gray):
    # Border logos and checklist typography can match across an entire set.
    small = cv2.resize(gray, (120, 120), interpolation=cv2.INTER_AREA)
    smooth = cv2.GaussianBlur(small, (3, 3), 0)
    edges = np.stack([cv2.Sobel(smooth, cv2.CV_32F, 1, 0), cv2.Sobel(smooth, cv2.CV_32F, 0, 1)], axis=2)
    return edges[24:-24, 24:-24]


class Artwork:
    """Screen out unsupported front pairs. Never grant a grade or variant match."""

    def __init__(self):
        self.features = lru_cache(maxsize=32)(_features)
        self.results = {}

    def supports(self, stock, order):
        # Repeated units of a purchase share originals. Cache this decision only
        # inside one read, after validating the current files for each card.
        key = stock[1], order[1]
        if key not in self.results:
            self.results[key] = self._compare(stock, order)
        return self.results[key]

    def _compare(self, stock, order):
        try:
            target, listing = self.features(*stock), self.features(*order)
            if target is None or listing is None:
                return False
            _, inliers, ratio, matrix = geometric_alignment(*target[:3], *listing[:3])
            if matrix is None or inliers < 12 or float(ratio) < 0.60:
                return False
            aligned = cv2.warpPerspective(listing[3], matrix, target[2][::-1],
                                          flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
            a, b = _central_edges(target[3]), _central_edges(aligned)
            similarity = np.sum(a * b) / max(1, np.linalg.norm(a) * np.linalg.norm(b))
            return bool(similarity >= 0.40)
        except cv2.error:
            return False


def _roles(observation, count):
    rows = observation.get('photos') or []
    roles = {p['index']: p['role'] for p in rows}
    if len(rows) != count or roles.keys() != set(range(count)):
        return {}
    return roles


def bound_roles(card, option, gallery, hashes, product):
    """Only use roles observed on this ordered gallery. Disagreements stay hidden."""
    sources = []
    if product and product['binding']['image_hashes'] == hashes:
        if not product['observations'].get('single_card'):
            return {}
        sources.append(_roles(product['observations'], len(hashes)))
    decision = option.get('visual_inference') or {}
    if decision.get('source') == 'purchase_multi_image':
        images = card['image_content_hashes']
        targets = [images[k] for k in ('front', 'back') if images.get(k)]
        binding = observation_binding(card, option['item_id'], option['evidence_hash'], targets, hashes)
        binding['gallery_sha256'] = digest(gallery)
        if (not images.get('front') or decision.get('gallery') != gallery
                or decision.get('evidence_binding') != binding):
            return {}
        sources.append(_roles(decision['observations'], len(hashes)))
    if not sources or not all(sources):
        return {}
    return {i: role for i, role in sources[0].items() if all(s[i] == role for s in sources)}


def comparison(stock_available, photos):
    """Choose the front by role, never by position among successfully loaded files."""
    trusted = [(role, url, original) for role, url, original in photos
               if role in ('front', 'back', 'detail') and url]
    front = next((url for role, url, _ in trusted if role == 'front'), None)
    if not stock_available:
        status = 'missing_stock' if front else 'missing_both'
    elif front:
        status = 'ready'
    else:
        status = 'unverified' if any(p[1] for p in photos) else 'missing_order'
    return dict(comparison_status=status, comparison_image_url=front,
                image_urls=[url for _, url, _ in trusted],
                original_image_urls=[url for _, _, url in trusted])


class ReviewPhotos:
    """Verify each archive object at most once per preview or locked recomputation."""

    def __init__(self, archive, upload_dir):
        self.upload_dir = upload_dir
        self.artwork = Artwork()
        self.archive = archive
        self.galleries = {}
        self.available = {}

    def bind(self, card, option, line, product):
        stock = bool(card.get('image_front_url') and card['image_content_hashes'].get('front'))
        key = self.archive.line_key(line)
        if key not in self.galleries:
            self.galleries[key] = self.archive.review_gallery(line)
        source = self.galleries[key]
        if not source:
            return comparison(stock, [])
        gallery, hashes = source
        roles = bound_roles(card, option, gallery, hashes, product)
        photos = []
        for i, key in enumerate(hashes):
            role = roles.get(i)
            if role not in ('front', 'back', 'detail'):
                continue
            if key not in self.available:
                self.available[key] = photo_bytes(self.archive.path('blobs', key), key) is not None
            url = f'/v1/purchase-cost/review/photos/{key}' if self.available[key] else None
            photos.append((role, url, gallery['image_urls'][i]))
        result = comparison(stock, photos)
        if stock and hashes and not photos:
            result['comparison_status'] = 'unverified'
        if product and result['comparison_status'] == 'ready':
            # These readings may veto an inferred repeat, never authorize one.
            printed = [f for f in product['observations'].get('fields', ())
                       if f['origin'] == 'printed' and roles.get(f['photo']) in ('front', 'back', 'detail')]
            result['printed_edition'] = {
                kind: sorted({printed_key(kind, f['value']) for f in printed if f['kind'] == kind})
                for kind in ('card_number', 'parallel')
            }
        if result['comparison_status'] == 'ready':
            front_hash = result['comparison_image_url'].rsplit('/', 1)[1]
            target = self.upload_dir / card['image_front_url'].removeprefix('/uploads/')
            result['artwork_supported'] = self.artwork.supports(
                (target, card['image_content_hashes']['front']),
                (self.archive.path('blobs', front_hash), front_hash),
            )
        return result
