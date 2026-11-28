from hashlib import sha256
from io import BytesIO

import pytest
from PIL import Image

from card_platform.knowledge_intake_observations import match_observations, record_observations


@pytest.fixture
def evidence():
    file = BytesIO()
    Image.new("RGB", (100, 160), "white").save(file, "PNG")
    image = file.getvalue()
    raw = {
        "image_kind": "single_card", "side": "back", "sport": "Basketball",
        "brand_name": "Panini", "product_name": "Donruss Optic",
        "season": "2023–24", "section": "Rookie Dual Signatures Gold",
        "card_number": "RDS-01", "subjects": ["Ausar Thompson", "Amen Thompson"],
        "parallel_name": "Gold", "serial_mark": "07/10",
    }
    observations = {key: {"raw": value, "box": [1, 2, 90, 150]} for key, value in raw.items()}
    source = {"url": "https://catalog.example/card/1", "capture_sha256": "a" * 64}
    reader = {"method": "ocr", "version": "reader-v1"}
    target = {
        "card_id": "official:example:30",
        "official_evidence": {"artifact": {"checksum": "b" * 64}},
        "identity": {"sport": "Basketball", "brand_name": "Panini", "product_name": "Donruss Optic",
                     "season_start": 2023, "season_end": 2024, "section": "Rookie Dual Signatures Gold",
                     "card_number": "RDS-01", "subjects": ["Amen Thompson", "Ausar Thompson"],
                     "parallel_name": "Gold", "serial_total": 10},
    }
    return image, observations, source, reader, target


def test_observation_receipt_records_raw_region_before_target_matching(evidence):
    image, observations, source, reader, target = evidence
    receipt = record_observations(image, observations=observations, source=source, reader=reader)
    assert receipt["image_sha256"] == sha256(image).hexdigest()
    assert receipt["observations"]["card_number"] == {"raw": "RDS-01", "box": [1, 2, 90, 150]}
    assert receipt["observations"]["source_variant_label"] is None
    assert "card_id" not in receipt
    decision = match_observations(image, receipt, target)
    assert decision["status"] == "accepted"
    assert decision["serial"] == {"number": 7, "total": 10}
    assert decision["card_id"] == target["card_id"]
    assert decision["observation_sha256"] == receipt["observation_sha256"]


@pytest.mark.parametrize(("field", "value"), [
    ("side", "front"), ("season", "2024–25"), ("card_number", "RDS-1"), ("parallel_name", "Silver"),
    ("serial_mark", "07/25"), ("subjects", ["Ausar Thompson", "Other player"]),
])
def test_contradictions_preserve_observed_and_expected_value(evidence, field, value):
    image, observations, source, reader, target = evidence
    observations[field]["raw"] = value
    receipt = record_observations(image, observations=observations, source=source, reader=reader)
    decision = match_observations(image, receipt, target, expected_side="back")
    assert decision["status"] == "conflict"
    assert decision["conflicts"][field]["observed"] == value
    assert decision["conflicts"][field]["expected"] is not None


def test_shared_back_without_parallel_evidence_is_isolated(evidence):
    image, observations, source, reader, target = evidence
    observations["parallel_name"] = None
    receipt = record_observations(image, observations=observations, source=source, reader=reader)
    decision = match_observations(image, receipt, target)
    assert decision["status"] == "isolated"
    assert "parallel_name" in decision["missing"]


def test_non_card_rejected_and_box_must_fit_actual_image(evidence):
    image, observations, source, reader, target = evidence
    observations["image_kind"]["raw"] = "packaging"
    receipt = record_observations(image, observations=observations, source=source, reader=reader)
    assert match_observations(image, receipt, target)["status"] == "rejected"
    observations["image_kind"]["box"] = [0, 0, 101, 159]
    with pytest.raises(ValueError, match="box"):
        record_observations(image, observations=observations, source=source, reader=reader)


def test_changed_image_or_receipt_cannot_be_replayed(evidence):
    image, observations, source, reader, target = evidence
    receipt = record_observations(image, observations=observations, source=source, reader=reader)
    with pytest.raises(ValueError, match="checksum"):
        match_observations(image + b"changed", receipt, target)
    receipt["observations"]["card_number"]["raw"] = "RDS-02"
    with pytest.raises(ValueError, match="checksum"):
        match_observations(image, receipt, target)
