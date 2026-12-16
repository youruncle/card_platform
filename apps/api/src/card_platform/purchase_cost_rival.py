"""Use a weak listing to rule out a rival, never as a new cost source."""

import re
import unicodedata

from card_platform.purchase_cost import evidence_hash, is_bundle_title, order_errors
from card_platform.purchase_cost_archive import validate_gallery_binding
from card_platform.purchase_cost_images import (
    PurchaseObservation,
    digest,
    printed_key,
    validate_observation_semantics,
)
from card_platform.purchase_cost_inference import SOFT_MISSING, apply_inference


def reviewable_rivals(card, preview, weak, scheduled, orders, unassigned):
    """Only extend a real multi-image review with one already verified lead."""
    hashes = card.get("image_content_hashes") or {}
    if not (card.get("card_number") and hashes.get("front") and hashes.get("back")):
        return []
    scheduled_ids = {row["unit_id"] for row in scheduled}
    choices = [row for row in preview if row["automatic"]]
    if len(choices) != 1 or choices[0]["unit_id"] not in scheduled_ids:
        return []
    lead = choices[0].get("visual_inference") or {}
    if lead.get("source") != "purchase_multi_image" or lead.get("verdict") != "same":
        return []

    lead_hashes = (lead.get("evidence_binding") or {}).get("candidate_sha256") or []
    if not lead_hashes:
        return []
    pending = {row["unit_id"] for row in weak} - scheduled_ids
    relevant = {row["order_id"] for row in preview if row["unit_id"] in pending}
    paid = {}
    for order in orders:
        if (
            order.external_order_id in relevant
            and not order_errors(order)
            and order.paid_total is not None
            and order.shipping_basis == "order"
            and order.shipping_method == "prepaid"
        ):
            receipt = evidence_hash(order)
            for line in order.lines:
                if line.quantity == 1 and not is_bundle_title(line.title):
                    paid[order.external_order_id, line.item_id] = receipt
    result = []
    for row in preview:
        if row["unit_id"] not in pending:
            continue
        ref = row["order_id"], row["item_id"]
        missing = set(row["missing"])
        # Preview already checks source, assignment, activity and receipt errors.
        if (
            paid.get(ref) == row["evidence_hash"]
            and unassigned.get(ref) == row["evidence_hash"]
            and not row["bundle_index"]
            and row["image_urls"]
            and {"球员姓名或知识库别名一致", "品牌一致"} <= set(row["reasons"])
            and "产品" in missing
            and missing <= SOFT_MISSING | {"限编"}
        ):
            result.append(
                dict(row, field_review_only=True, rejection_only=True, lead_hashes=lead_hashes)
            )
    return result


def _literal(value):
    raw = unicodedata.normalize("NFKC", value).strip()
    if re.fullmatch(
        r"(?:no\.\s*|#\s*|卡号\s*:\s*)?(?:[a-z]+[ -]?)?[0-9]+[a-z]*", raw, re.IGNORECASE
    ):
        return printed_key("card_number", raw)
    return None


def _back_number(fields, back):
    numbers = [field for field in fields if field.kind == "card_number"]
    if len(numbers) != 1:
        return None
    number = numbers[0]
    value = _literal(number.value)
    if number.origin != "printed" or number.photo != back or _literal(number.text) != value:
        return None
    return value


def different_back_number(card, row, evidence):
    """Replay both bindings first. Only a literal, distinct back number can exclude."""
    if (
        evidence.get("source") != "purchase_multi_image"
        or evidence.get("verdict") != "different"
        or evidence.get("reasons") != ["printed_card_number_conflict"]
        or evidence.get("schema_repair_attempted")
    ):
        return False
    try:
        binding = evidence["evidence_binding"]
        gallery = evidence["gallery"]
        photos = binding["candidate_sha256"]
        validate_gallery_binding(row, gallery, len(photos))
        observation = PurchaseObservation.model_validate(evidence["observations"])
        roles = [p.role for p in observation.photos]
        primary = gallery["image_urls"].index(row["image_urls"][0])
        card_images = {photos[p.index] for p in observation.photos if p.role in {"front", "back"}}
        if (
            binding.get("gallery_sha256") != digest(gallery)
            or len(set(binding["target_sha256"])) != 2
            or len(set(photos)) != len(photos)
            or card_images.intersection(binding["target_sha256"])
            or card_images.intersection(row.get("lead_hashes", ()))
            or not any(
                p.index == primary and p.role in {"front", "back"} for p in observation.photos
            )
            or len(set(gallery["image_urls"])) != len(photos)
            or roles.count("front") != 1
            or roles.count("back") != 1
            or set(roles) - {"front", "back", "detail", "advertisement"}
            or not observation.front_back_consistent
            or validate_observation_semantics(observation)
        ):
            return False
        back = next(p.index for p in observation.photos if p.role == "back")
        left = _back_number(observation.target_fields, 1)
        right = _back_number(observation.candidate_fields, back)
        if (
            not left
            or not right
            or left != _literal(str(card.get("card_number")))
            or int(re.sub("[^0-9]", "", left)) == int(re.sub("[^0-9]", "", right))
        ):
            return False
        checked = apply_inference(card, row, evidence)
        return (
            "printed_card_number_conflict" in set(checked["conflicts"]) - set(row["conflicts"])
            and checked.get("visual_inference") == evidence
        )
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return False
