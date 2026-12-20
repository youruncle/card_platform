"""Bind review pictures to the owner, receipt, gallery order and original bytes."""
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from io import BytesIO

import cv2
import numpy as np
from PIL import Image

from card_platform.domain.card_identity import CardIdentityResolver
from card_platform.domain.number_roles import non_catalog_number_role
from card_platform.image_geometry import geometric_alignment
from card_platform.purchase_cost_images import (
    MAX_BYTES, FieldObservation, digest, observation_binding, printed_fields, printed_key,
    small_card_number_typo, validate_photo,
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
            # MPO stores a primary JPEG followed by auxiliary images. Serve
            # the original bytes so the archived receipt digest still holds.
            media = 'image/jpeg' if image.format == 'MPO' else Image.MIME.get(image.format)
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

    def supports(self, stock, order, *, strong=False):
        # Repeated units of a purchase share originals. Cache this decision only
        # inside one read, after validating the current files for each card.
        key = stock[1], order[1]
        if key not in self.results:
            self.results[key] = self._compare(stock, order)
        return self.results[key] >= (40 if strong else 12)

    def _compare(self, stock, order):
        try:
            target, listing = self.features(*stock), self.features(*order)
            if target is None or listing is None:
                return 0
            _, inliers, ratio, matrix = geometric_alignment(*target[:3], *listing[:3])
            if matrix is None or inliers < 12 or float(ratio) < 0.60:
                return 0
            aligned = cv2.warpPerspective(listing[3], matrix, target[2][::-1],
                                          flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
            a, b = _central_edges(target[3]), _central_edges(aligned)
            similarity = np.sum(a * b) / max(1, np.linalg.norm(a) * np.linalg.norm(b))
            return inliers if similarity >= 0.40 else 0
        except cv2.error:
            return 0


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


def comparison(stock_available, photos, *, preferred=None):
    """Keep the two sides independent. One file cannot attest to two roles."""
    roles = defaultdict(set)
    for role, url, _ in photos:
        if url:
            roles[url].add(role)
    trusted = [(role, url, original) for role, url, original in photos
               if role in ('front', 'back', 'detail') and url and len(roles[url]) == 1]

    def side(name):
        urls = [url for role, url, _ in trusted if role == name]
        choice = (preferred or {}).get(name)
        return choice if choice in urls else next(iter(urls), None)

    front, back = side('front'), side('back')
    unknown = any(role in (None, 'unknown') or (url and len(roles[url]) > 1)
                  for role, url, _ in photos)
    absent = 'unverified' if unknown else 'missing_order'
    if not stock_available:
        status = 'missing_stock' if front else 'missing_both'
    else:
        status = 'ready' if front else absent
    note = None
    if not photos:
        note = '未取得有效订单图库，请重新准备订单图片'
    elif not front or not back:
        if unknown:
            note = '图库中有图片无法核实正反面，已隐藏未核实图片'
        elif any(not url and role in ('front', 'back') for role, url, _ in photos):
            note = '部分订单原图缺失或校验失败，请重新准备订单图片'
        else:
            note = '订单图库未提供可核实的' + ('正面图' if not front else '背面图')
    return dict(comparison_status=status, comparison_image_url=front,
                comparison_back_status='ready' if back else absent, comparison_back_image_url=back,
                photo_note=note,
                image_urls=[url for _, url, _ in trusted],
                original_image_urls=[url for _, _, url in trusted])


def _printed_evidence(card, result, fields, available_roles):
    """An observed number can veto an offer, never establish a match on its own."""
    # The original gallery indices can be sparse after filtering broken files.
    count = max(available_roles, default=-1) + 1
    readings = (FieldObservation.model_validate(f) for f in fields if f['kind'] in ('card_number', 'parallel'))
    printed = [f for f in printed_fields(readings, available_roles, count)
               if f.kind != 'card_number' or not non_catalog_number_role(f.value, [f.text])]
    result['printed_edition'] = {
        kind: sorted({printed_key(kind, f.value) for f in printed if f.kind == kind})
        for kind in ('card_number', 'parallel')
    }
    inventory = str(CardIdentityResolver().resolve(card).card_number or '').strip()
    expected = printed_key('card_number', inventory)
    numbers = result['printed_edition']['card_number']
    if not expected or not numbers or numbers == [expected]:
        return
    if len(numbers) != 1 or not numbers[0] or small_card_number_typo(expected, numbers[0]):
        result['photo_uncertain'] = '订单印刷卡号有歧义，请核对版本'
        return
    observed = next(f.value for f in printed if f.kind == 'card_number')
    result['photo_conflict'] = f'订单印刷卡号 {observed} 与库存卡号 {inventory} 不符'


class ReviewPhotos:
    """Verify each archive object at most once per preview or locked recomputation."""

    def __init__(self, archive, upload_dir):
        self.upload_dir = upload_dir
        self.artwork = Artwork()
        self.archive = archive
        self.galleries = {}
        self.products = {}
        self.available = {}

    def _original(self, key):
        path = self.archive.path('blobs', key)
        if key not in self.available:
            self.available[key] = photo_bytes(path, key) is not None
        return (path, key) if self.available[key] else None

    def _infer_pair(self, targets, originals):
        """Only a two-sided, unambiguous alignment may fill absent labels."""
        if len(targets) != 2 or len(originals) < 2:
            return {}
        matches = {}
        for i, original in originals.items():
            sides = [side for side, target in targets.items()
                     if self.artwork.supports(target, original, strong=True)]
            if len(sides) == 1:
                matches[i] = sides[0]
        return matches if set(matches.values()) == {'front', 'back'} else {}

    def bind(self, card, option, line, product):
        targets = {}
        for side in ('front', 'back'):
            url = card.get(f'image_{side}_url')
            sha = card['image_content_hashes'].get(side)
            if url and sha:
                targets[side] = self.upload_dir / url.removeprefix('/uploads/'), sha
        stock = 'front' in targets
        key = self.archive.line_key(line)
        if key not in self.galleries:
            self.galleries[key] = self.archive.review_gallery(line)
        source = self.galleries[key]
        if not source:
            return comparison(stock, [])
        gallery, hashes = source
        partial = False
        if product is None:
            if key not in self.products:
                self.products[key] = self.archive.review_product(line, gallery)
            product = self.products[key]
            partial = product is not None
        roles = bound_roles(card, option, gallery, hashes, product)
        # Never reinterpret a disputed, non-single-card or stale pair observation.
        infer = (not product and not option.get('visual_inference') and not option.get('bundle_index')
                 and len(targets) == 2 and len(hashes) > 1 and not self.archive.has_product_index(line))
        originals = {i: image for i, sha in enumerate(hashes)
                     if (infer or roles.get(i) in ('front', 'back', 'detail'))
                     and (image := self._original(sha))}
        if infer:
            roles = self._infer_pair(targets, originals)
        result = self._compare_gallery(targets, gallery['image_urls'], hashes, originals, roles)
        if infer and roles:
            result.update(photo_inferred=True, photo_note='通过库存正背面图案定位订单双面，请人工核对')
        incomplete = any(i not in originals for i, role in roles.items() if role in ('front', 'back', 'detail'))
        if (partial or incomplete) and result['comparison_status'] == 'ready':
            result['photo_uncertain'] = '订单图库不完整，请核对可用的原图'
        fields = list(product['observations'].get('fields', ())) if product else []
        decision = option.get('visual_inference') or {}
        if roles and decision.get('source') == 'purchase_multi_image':
            fields.extend(decision['observations'].get('candidate_fields', ()))
        if fields or (product and result['comparison_status'] == 'ready'):
            # A partial archive can retain a complete transcript. Ignore all
            # readings on absent files, even if a sibling photo still exists.
            verified = {url.rsplit('/', 1)[-1] for url in result['image_urls']}
            available = {i: role for i, role in roles.items() if hashes[i] in verified}
            _printed_evidence(card, result, fields, available)
        return result

    def _compare_gallery(self, targets, urls, hashes, originals, roles):
        photos, preferred = [], {}
        # Retain other occurrences of the same file when checking for conflicting roles.
        verified = {hashes[i] for i in originals}
        for i, sha in enumerate(hashes):
            role = roles.get(i)
            url = f'/v1/purchase-cost/review/photos/{sha}' if sha in verified else None
            photos.append((role, url, urls[i]))
            if (i in originals and role in targets and role not in preferred
                    and (role == 'front' or list(roles.values()).count(role) > 1)
                    and self.artwork.supports(targets[role], originals[i])):
                preferred[role] = url
        result = comparison('front' in targets, photos, preferred=preferred)
        if result['comparison_status'] == 'ready':
            result['artwork_supported'] = preferred.get('front') == result['comparison_image_url']
        return result
