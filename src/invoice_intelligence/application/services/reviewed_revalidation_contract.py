"""仅允许提交异常或已逐字段审核的质量告警进入保存事实重校验。"""

from collections.abc import Mapping
from typing import Any

from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.workflow import HumanCorrection, HumanReviewAction

QUALITY_ANOMALY_CODES = frozenset({"batch_native_resolution_low", "batch_clarity_low"})
QUALITY_REVIEW_RULES = frozenset({
    "image_resolution", "image_clarity",
    *(f"provider_anomaly.{code}" for code in QUALITY_ANOMALY_CODES),
})


def complete_review_confirmations(
    review: HumanCorrection, payload: Mapping[str, Any],
) -> bool:
    schema_fields = set(InvoiceExtraction.model_fields)
    invoice = payload.get("invoice")
    return (
        isinstance(invoice, dict) and set(invoice) == schema_fields
        and len(review.fields) == len(schema_fields)
        and all(getattr(field, "action", None) is HumanReviewAction.CONFIRM_CORRECT
                for field in review.fields)
        and {field.field_path for field in review.fields} == schema_fields
    )


def reviewed_revalidation_allowed(
    request: Mapping[str, Any], payload: Mapping[str, Any],
) -> bool:
    fields = request.get("fields")
    if not isinstance(fields, list) or not fields:
        return False
    quality_review = False
    missing_review = False
    for field in fields:
        if not isinstance(field, dict) or field.get("field_path") is not None:
            return False
        rules = field.get("triggered_rules")
        if rules == ["human_correction_payload"]:
            continue
        if rules == ["provider_anomaly.MISSING_FIELD"]:
            missing_review = True
            continue
        if (not isinstance(rules, list) or not rules
                or any(not isinstance(rule, str) or rule not in QUALITY_REVIEW_RULES
                       for rule in rules)):
            return False
        quality_review = True
    if missing_review and not reviewed_missing_fields(payload):
        return False
    if not quality_review:
        return True
    invoice = payload.get("invoice")
    evidence = payload.get("field_evidence")
    schema_fields = set(InvoiceExtraction.model_fields)
    if (not isinstance(invoice, dict) or set(invoice) != schema_fields
            or not isinstance(evidence, list) or len(evidence) != len(schema_fields)):
        return False
    confirmed = set()
    for item in evidence:
        if (not isinstance(item, dict) or item.get("source") != "human_correction"
                or item.get("readability") != "readable" or item.get("ambiguous", False)
                or item.get("field_path") not in schema_fields):
            return False
        confirmed.add(item["field_path"])
    return confirmed == schema_fields


def reviewed_missing_fields(payload: Mapping[str, Any]) -> bool:
    invoice = payload.get("invoice")
    evidence = payload.get("field_evidence")
    if (not isinstance(invoice, dict) or set(invoice) != set(InvoiceExtraction.model_fields)
            or not isinstance(evidence, list)):
        return False
    null_fields = {path for path, value in invoice.items() if value is None}
    if not null_fields:
        return False
    for path in null_fields:
        matches = [item for item in evidence
                   if isinstance(item, dict) and item.get("field_path") == path]
        if (len(matches) != 1 or matches[0].get("source") != "human_correction"
                or matches[0].get("readability") != "readable"
                or matches[0].get("ambiguous", False)):
            return False
    return True


def missing_review_confirmations(
    review: HumanCorrection, payload: Mapping[str, Any], original: Mapping[str, Any],
) -> bool:
    if not reviewed_missing_fields(payload) or payload.get("invoice") != original.get("invoice"):
        return False
    evidence = payload.get("field_evidence", [])
    human_paths = [item.get("field_path") for item in evidence
                   if isinstance(item, dict) and item.get("source") == "human_correction"]
    review_paths = [field.field_path for field in review.fields]
    return (
        bool(review_paths) and len(review_paths) == len(set(review_paths))
        and len(human_paths) == len(set(human_paths))
        and set(review_paths) == set(human_paths)
        and all(field.action is HumanReviewAction.CONFIRM_CORRECT for field in review.fields)
    )
