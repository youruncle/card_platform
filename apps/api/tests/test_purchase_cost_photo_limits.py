"""Size and provenance boundaries for purchase gallery photos."""

from hashlib import sha256
from io import BytesIO
from struct import pack
from uuid import uuid4
from zlib import crc32

import pytest
from PIL import Image, features

from card_platform.purchase_cost_archive import PurchaseArchive, validate_gallery_binding
from card_platform.purchase_cost_images import validate_photo


def _jpeg_header(width, height, *, mode="RGB", progressive=False, mpo=False):
    """Set SOF dimensions in a tiny fixture for header validation only."""
    output = BytesIO()
    frame = Image.new(mode, (16, 16))
    if mpo:
        frame.save(output, "MPO", save_all=True, append_images=[frame.copy()])
    else:
        frame.save(output, "JPEG", progressive=progressive)
    data = bytearray(output.getvalue())
    start = data.index(b"\xff\xc2" if progressive else b"\xff\xc0") + 5
    data[start : start + 4] = pack(">HH", height, width)
    return bytes(data)


@pytest.mark.parametrize("size", [(6048, 5376), (8192, 4096), (4096, 8192)])
def test_baseline_rgb_jpeg_accepts_up_to_32_mipixels(size):
    validate_photo(_jpeg_header(*size))


@pytest.mark.parametrize(
    "size",
    [
        (8192, 4097),  # One row beyond 32 Mi pixels
        (8193, 4000),  # Inside the extended area but the edge is too long
        (4000, 8193),
        (15, 128),
        (128, 15),
    ],
)
def test_rgb_jpeg_still_rejects_excessive_area_edges_and_thumbnails(size):
    with pytest.raises(ValueError, match="photo_dimensions_or_format"):
        validate_photo(_jpeg_header(*size))


def test_original_area_keeps_its_edge_and_minimum_size_rules():
    validate_photo(_jpeg_header(10000, 3200))
    validate_photo(_jpeg_header(16, 16))


@pytest.mark.parametrize(
    "options", [{"mode": "L"}, {"mode": "CMYK"}, {"progressive": True}, {"mpo": True}]
)
def test_other_jpeg_modes_and_mpo_keep_the_original_32_megapixel_limit(options):
    validate_photo(_jpeg_header(8000, 4000, **options))
    with pytest.raises(ValueError, match="photo_dimensions_or_format"):
        validate_photo(_jpeg_header(8000, 4001, **options))


@pytest.mark.parametrize("format_name", ["PNG", "WEBP"])
def test_png_and_webp_keep_the_original_32_megapixel_limit(format_name):
    if format_name == "WEBP" and not features.check("webp"):
        pytest.skip("Pillow build lacks WebP")
    stream = BytesIO()
    Image.new("RGB", (16, 16)).save(stream, format_name)
    header = bytearray(stream.getvalue())

    def sized(height):
        if format_name == "PNG":
            header[16:24] = pack(">II", 8000, height)
            header[29:33] = pack(">I", crc32(header[12:29]))  # IHDR checksum
        else:
            start = header.index(b"\x9d\x01\x2a") + 3  # VP8 key frame
            header[start : start + 4] = pack("<HH", 8000, height)
        return bytes(header)

    validate_photo(sized(4000))
    with pytest.raises(ValueError, match="photo_dimensions_or_format"):
        validate_photo(sized(4001))


def test_unsupported_format_remains_excluded_even_at_valid_size():
    stream = BytesIO()
    Image.new("RGB", (16, 16)).save(stream, "BMP")
    with pytest.raises(ValueError, match="photo_dimensions_or_format"):
        validate_photo(stream.getvalue())


def test_byte_limits_remain_independent_of_pixel_allowance():
    photo = _jpeg_header(8192, 4096)
    with pytest.raises(ValueError, match="photo_bytes"):
        validate_photo(photo, max_bytes=len(photo) - 1)
    with pytest.raises(ValueError, match="photo_bytes"):
        validate_photo(b"")
    limit = 10 * 1024 * 1024
    with pytest.raises(ValueError, match="photo_bytes"):
        validate_photo(photo.ljust(limit + 1, b"\0"))
    validate_photo(photo.ljust(limit, b"\0"))


ITEM = "https://cardhobby.com.cn/market/item/123"
FRONT = "https://images.cardhobby.com/front.jpg"
BACK = "https://images.cardhobby.com/back.jpg"
LINE = {"item_id": "123", "item_url": ITEM, "image_urls": [FRONT]}


def test_archive_round_trip_preserves_original_bytes_and_rejects_changed_photo(tmp_path):
    archive = PurchaseArchive(tmp_path, uuid4())
    gallery = {"source_url": ITEM, "image_urls": [FRONT, BACK]}
    photos = [_jpeg_header(6048, 5376), _jpeg_header(16, 16)]
    archive.save_gallery(LINE, gallery, photos)
    assert archive.gallery(LINE) == (gallery, photos)
    archive.path("blobs", sha256(photos[0]).hexdigest()).write_bytes(photos[1])
    assert archive.gallery(LINE) is None


@pytest.mark.parametrize(
    ("source", "urls", "count"),
    [
        (ITEM + "4", [FRONT, BACK], 2),
        (ITEM, [FRONT, "https://invalid.example/photo.jpg"], 2),
        (ITEM, [BACK], 1),
        (ITEM, [FRONT, BACK], 1),
        (ITEM, [FRONT] + [f"{BACK}?n={i}" for i in range(6)], 7),
    ],
)
def test_gallery_still_requires_receipt_source_primary_and_all_photos(source, urls, count):
    with pytest.raises(ValueError, match="unbound purchase gallery"):
        validate_gallery_binding(LINE, {"source_url": source, "image_urls": urls}, count)
