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


def test_dont_promote_details_or_ad_when_front_is_gone():
    result = comparison(True, [
        ("front", None, "first"), ("detail", "crop", "second"),
        ("advertisement", "ad", "third"),
    ])
    assert result["comparison_status"] != "ready" and result["comparison_image_url"] is None
    assert result["image_urls"] == ["crop"]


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
