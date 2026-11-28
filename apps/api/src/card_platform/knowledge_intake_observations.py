"""Record image-only observations before comparing them with frozen card facts."""

from collections import Counter
from hashlib import sha256
import re
from urllib.parse import urlsplit

from card_platform.knowledge_intake_sources import content_hash
from card_platform.knowledge_media import validate_image

OBSERVATION_CONTRACT = "knowledge-image-observation-v1"
DECISION_CONTRACT = "knowledge-image-match-v1"
CORE_FIELDS = ("sport", "brand_name", "product_name", "season", "section", "card_number", "subjects", "parallel_name")
OPTIONAL_FIELDS = ("source_variant_label", "serial_mark")
FIELDS = ("image_kind", "side", *CORE_FIELDS, *OPTIONAL_FIELDS)
BASE_SECTIONS = {"base", "base set", "base card", "base cards", "base rated rookies"}


def _text(value):
    return isinstance(value, str) and 0 < len(value.strip()) and len(value) <= 240


def _checksum(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def record_observations(image, *, observations, source, reader):
    """Capture raw values and pixel boxes without access to a target identity."""
    if set(observations) - set(FIELDS):
        raise ValueError("unknown_observation_field")
    url = urlsplit(source.get("url", ""))
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or not _checksum(source.get("capture_sha256"))):
        raise ValueError("observation_source_requires_https_url_and_capture_checksum")
    method = reader.get("method")
    if method not in {"ocr", "model"} or not _text(reader.get("version")):
        raise ValueError("observation_reader_requires_method_and_version")
    reader_fields = ("method", "version", "model", "prompt_version", "preprocessing_version")
    if method == "model" and not all(_text(reader.get(key)) for key in reader_fields[2:]):
        raise ValueError("model_observation_requires_replay_metadata")
    info = validate_image(image)
    width, height = info["width"], info["height"]
    entries = dict.fromkeys(FIELDS)
    for field, evidence in observations.items():
        if evidence is None:
            continue
        if not isinstance(evidence, dict) or evidence.keys() != {"raw", "box"}:
            raise ValueError("observation_requires_raw_value_and_box")
        raw, box = evidence["raw"], evidence["box"]
        if (not isinstance(box, (list, tuple)) or len(box) != 4
                or any(type(value) is not int for value in box)
                or not (0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height)):
            raise ValueError("observation_box_outside_image")
        if field == "subjects":
            if not isinstance(raw, list) or not 1 <= len(raw) <= 16 or not all(_text(value) for value in raw):
                raise ValueError("observation_requires_visible_subjects")
            raw = list(raw)
        elif not _text(raw):
            raise ValueError("unreadable_observation_must_be_null")
        if field == "side" and raw not in {"front", "back"}:
            raise ValueError("observation_side_must_be_front_or_back")
        if field == "image_kind" and raw not in {"single_card", "multiple_cards", "packaging", "other"}:
            raise ValueError("invalid_observation_image_kind")
        entries[field] = {"raw": raw, "box": list(box)}
    receipt = {
        "contract": OBSERVATION_CONTRACT,
        "image_sha256": sha256(image).hexdigest(),
        "image_size": [width, height],
        "source": {"url": source["url"], "capture_sha256": source["capture_sha256"]},
        "reader": {key: reader[key] for key in reader_fields if key in reader},
        "observations": entries,
    }
    return {**receipt, "observation_sha256": content_hash(receipt)}


def _label(value):
    return " ".join(value.split()).casefold()


def _season(value):
    match = re.fullmatch(r"(\d{4})(?:\s*[-–—/]\s*(\d{2}|\d{4}))?", value.strip())
    if not match:
        return None
    start, end = match.groups()
    if end and len(end) == 2:
        end = str(int(start) + ((int(end) - int(start)) % 100))
    return int(start), int(end or start)


def _serial(value):
    match = re.fullmatch(r"\s*(\d{1,6})\s*/\s*(\d{1,6})\s*", value)
    if match:
        number, total = map(int, match.groups())
        if 0 < number <= total:
            return {"number": number, "total": total}
    return None


def match_observations(image, receipt, target, *, expected_side=None):
    """Compare a fixed receipt with a catalog row and return a single-face decision."""
    if sha256(image).hexdigest() != receipt.get("image_sha256"):
        raise ValueError("observation_image_checksum_mismatch")
    if record_observations(
        image, observations=receipt["observations"], source=receipt["source"], reader=receipt["reader"]
    ) != receipt:
        raise ValueError("observation_receipt_checksum_mismatch")
    if expected_side not in {None, "front", "back"}:
        raise ValueError("invalid_expected_side")
    artifact_sha = target.get("official_evidence", {}).get("artifact", {}).get("checksum")
    if not _text(target.get("card_id")) or not _checksum(artifact_sha):
        raise ValueError("observation_target_requires_card_and_artifact_checksum")
    identity = target["identity"]
    observed = {key: evidence["raw"] if evidence else None for key, evidence in receipt["observations"].items()}
    expected = {key: identity.get(key) for key in CORE_FIELDS if key != "season"}
    expected["season"] = (identity.get("season_start"), identity.get("season_end"))
    if expected["parallel_name"] is None and _label(expected["section"] or "") in BASE_SECTIONS:
        expected["parallel_name"] = "Base"
    expected["source_variant_label"] = identity.get("source_variant_label")
    expected["serial_mark"] = identity.get("serial_total")
    expected["side"] = expected_side
    serial = _serial(observed["serial_mark"]) if observed["serial_mark"] else None
    missing, conflicts = [], {}
    for key, raw in observed.items():
        if key == "image_kind":
            if raw is None:
                missing.append(key)
            continue
        wanted = expected[key]
        if raw is None:
            if not (key in OPTIONAL_FIELDS and wanted is None):
                missing.append(key)
            continue
        if key == "side" and wanted is None:
            continue
        if key == "season":
            actual = _season(raw)
            unknown = actual is None or None in wanted
        elif key == "serial_mark":
            actual = serial["total"] if serial else None
            unknown = actual is None or wanted is None
        elif key == "subjects":
            actual = Counter(map(_label, raw))
            unknown = not isinstance(wanted, list) or not wanted or not all(_text(name) for name in wanted)
        else:
            actual = _label(raw)
            unknown = not _text(wanted)
        if unknown:
            missing.append(key)
            continue
        comparison = (Counter(map(_label, wanted)) if key == "subjects"
                      else wanted if key in {"season", "serial_mark"} else _label(wanted))
        if actual != comparison:
            conflicts[key] = {"observed": raw, "expected": list(wanted) if key == "season" else wanted}
    kind = observed["image_kind"]
    if kind is not None and kind != "single_card":
        status, reason = "rejected", "image_is_not_a_single_card"
    elif conflicts:
        status, reason = "conflict", "visible_fields_disagree_with_frozen_target"
    elif missing:
        status, reason = "isolated", "insufficient_exact_card_evidence"
    else:
        status, reason = "accepted", "observed_fields_match_frozen_target"
    return {
        "contract": DECISION_CONTRACT,
        "status": status,
        "reason": reason,
        "card_id": target["card_id"],
        "artifact_sha256": artifact_sha,
        "target_sha256": content_hash({"card_id": target["card_id"], "identity": identity, "artifact": artifact_sha,
                                       "expected_side": expected_side}),
        "observation_sha256": receipt["observation_sha256"],
        "image_sha256": receipt["image_sha256"],
        "side": observed["side"],
        "serial": serial,
        "missing": missing,
        "conflicts": conflicts,
    }
