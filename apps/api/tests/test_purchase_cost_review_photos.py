"""Original-file and artwork checks for the purchase review queue."""
from hashlib import sha256
from io import BytesIO

import numpy as np
import pytest
from PIL import Image

from card_platform.purchase_cost_images import digest, observation_binding
from card_platform.purchase_cost_review_photos import bound_roles, comparison, photo_bytes


def jpeg(image):
    data = BytesIO()
    image.save(data, format="JPEG")
    return data.getvalue()


def test_truncated_jpeg_header_is_not_a_comparison(tmp_path):
    path = tmp_path / "bad"
    data = jpeg(Image.new("RGB", (128, 256), "navy"))[:-30]
    path.write_bytes(data)
    assert photo_bytes(path, sha256(data).hexdigest()) is None


def test_mpo_primary_jpeg_is_viewable_without_changing_the_bound_bytes(tmp_path):
    data = BytesIO()
    Image.new("RGB", (96, 128), "blue").save(
        data, format="MPO", save_all=True, append_images=[Image.new("RGB", (96, 128), "gray")])
    raw = data.getvalue()
    path = tmp_path / "original"
    path.write_bytes(raw)
    assert photo_bytes(path, sha256(raw).hexdigest()) == (raw, "image/jpeg")
    assert photo_bytes(path, "a" * 64) is None


def test_sides_are_independent_and_never_use_a_crop_or_a_duplicate():
    result = comparison(True, [("advertisement", "poster", "a"), ("front", None, "b"),
                               ("detail", "crop", "c"), ("back", "reverse", "d")])
    assert not result["comparison_image_url"] and result["comparison_status"] != "ready"
    assert result["comparison_back_status"] == "ready" and result["comparison_back_image_url"] == "reverse"
    assert result["image_urls"] == ["crop", "reverse"] and result["original_image_urls"] == ["c", "d"]
    duplicate = comparison(True, [("back", "same", "a"), ("front", "same", "b")])
    assert not duplicate["comparison_back_image_url"] and not duplicate["comparison_image_url"]
    assert not duplicate["image_urls"]


def test_unlabelled_gallery_requires_distinct_matches_to_both_stock_sides(tmp_path):
    from card_platform.purchase_cost_review_photos import ReviewPhotos

    class Archive:
        def line_key(self, line):
            return "album"

        def review_gallery(self, line):
            return {"image_urls": ["a", "b", "c"]}, hashes

        def review_product(self, line, gallery):
            return None

        def has_product_index(self, line):
            return line.get("has_index", False)

        def path(self, kind, key):
            return tmp_path / key

    def save(name, seed):
        pattern = np.random.default_rng(seed).integers(0, 255, (128, 96), dtype=np.uint8)
        data = jpeg(Image.fromarray(pattern).resize((288, 384)))
        key = sha256(data).hexdigest()
        (tmp_path / (name or key)).write_bytes(data)
        return key

    card = dict(image_front_url="/uploads/a", image_back_url="/uploads/b",
                image_content_hashes={"front": save("a", 1), "back": save("b", 2)})
    hashes = [save(None, 2), save(None, 3), save(None, 1)]
    result = ReviewPhotos(Archive(), tmp_path).bind(card, {}, {}, None)
    assert result["comparison_image_url"].endswith(hashes[2])
    assert result["comparison_back_image_url"].endswith(hashes[0])
    assert len(result["image_urls"]) == 2 and result["photo_inferred"]
    stale = ReviewPhotos(Archive(), tmp_path).bind(card, {}, {"has_index": True}, None)
    assert not stale["image_urls"]
    hashes[0] = save(None, 4)
    incomplete = ReviewPhotos(Archive(), tmp_path).bind(card, {}, {}, None)
    assert not incomplete["image_urls"]


def test_matching_later_front_wins_without_using_advertisement_or_reverse():
    from card_platform.purchase_cost_review_photos import ReviewPhotos

    reader = ReviewPhotos(None, None)
    reader.artwork.supports = lambda stock, order: order[1] in {"ad", "right", "back"}
    hashes = ["ad", "wrong", "back", "right"]
    roles = dict(enumerate(["advertisement", "front", "back", "front"]))
    originals = {i: (None, h) for i, h in enumerate(hashes) if i}
    result = reader._compare_gallery({"front": (None, "stock")}, hashes, hashes, originals, roles)
    assert result["comparison_image_url"].endswith("/right") and result["artwork_supported"]
    assert result["comparison_back_image_url"].endswith("/back")
    assert result["original_image_urls"] == ["wrong", "back", "right"]
    duplicated = reader._compare_gallery({"front": (None, "stock")}, hashes,
                                         ["right", "wrong", "back", "right"], originals, roles)
    assert not duplicated["artwork_supported"]
    assert "right" not in duplicated["original_image_urls"]


def test_dont_promote_details_or_ad_when_front_is_gone():
    result = comparison(True, [
        ("front", None, "first"), ("detail", "crop", "second"),
        ("advertisement", "ad", "third"),
    ])
    assert result["comparison_status"] != "ready" and result["comparison_image_url"] is None
    assert result["image_urls"] == ["crop"]


@pytest.mark.parametrize("value,text", [
    ("N/A", "N/A"), ("unknown", "unknown"), ("未见", "未见"), ("23", "球衣号 23"),
    ("CMP123456", "CMP123456"),
])
def test_placeholder_jersey_and_tracking_numbers_do_not_exclude_an_order(value, text):
    from card_platform.purchase_cost_review_photos import _printed_evidence

    result = {}
    fields = [dict(origin="printed", kind="card_number", value=value, text=text, photo=1)]
    _printed_evidence({"card_number": "151"}, result, fields, {1: "back"})
    assert not result["printed_edition"]["card_number"] and "photo_conflict" not in result


def test_gallery_order_stock_and_role_disagreement_invalidate_proof():
    card = dict(image_content_hashes={"front": "stock", "back": "reverse"})
    hashes = ["x", "y"]
    gallery = dict(image_urls=["ad", "card"])
    binding = observation_binding(card, "product", "receipt", ["stock", "reverse"], hashes)
    binding["gallery_sha256"] = digest(gallery)
    photos = [dict(index=1, role="front"), dict(index=0, role="advertisement")]
    decision = dict(source="purchase_multi_image", gallery=gallery, evidence_binding=binding,
                    observations=dict(photos=photos))
    option = dict(visual_inference=decision, item_id="product", evidence_hash="receipt")
    assert bound_roles(card, option, gallery, hashes, None) == {0: "advertisement", 1: "front"}
    assert not bound_roles(card, option, gallery, hashes[::-1], None)
    assert not bound_roles(card, option, {"image_urls": ["card", "ad"]}, hashes, None)
    product = dict(binding={"image_hashes": hashes}, observations=dict(
        single_card=True, photos=[dict(index=0, role="front"), dict(index=1, role="detail")]))
    assert not bound_roles(card, option, gallery, hashes, product)
    card["image_content_hashes"]["front"] = "changed"
    assert not bound_roles(card, option, gallery, hashes, None)


@pytest.mark.parametrize("different", [True, False])
def test_common_printed_frame_does_not_prove_central_artwork(tmp_path, different):
    from card_platform.purchase_cost_review_photos import Artwork

    rng = np.random.default_rng(24)
    source = rng.integers(0, 255, (180, 120), dtype=np.uint8)
    other = source.copy()
    if different:
        other[30:-30, 20:-20] = rng.integers(0, 255, (120, 80), dtype=np.uint8)

    def write(name, img):
        path = tmp_path / name
        content = jpeg(img)
        path.write_bytes(content)
        return path, sha256(content).hexdigest()

    a = write("a", Image.fromarray(source).resize((360, 540)))
    b = write("b", Image.fromarray(other).resize((300, 450)).rotate(90, expand=True))
    assert Artwork().supports(a, b) == (not different)
