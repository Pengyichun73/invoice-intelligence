"""纯验收逻辑：不访问模型，不写业务事实，不持久化字段值。"""

import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal

from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.null_semantics import equivalent_null_values
from invoice_intelligence.domain.temporal import parse_current_date

FIELDS = tuple(InvoiceExtraction.model_fields)
HUMAN_KINDS = frozenset({"human_gold", "human_legacy_gold", "human_review", "local_human"})
SCORING_POLICY_VERSION = "strict-and-business-null-semantics-v2"
FORMAT_COMPATIBLE_FIELDS = frozenset({"invoice_remark", "voucher_number"})
_HYPHEN_SPACING = re.compile(r"[ \u00a0\u3000]*-[ \u00a0\u3000]*")


def canonical_value(path, value):
    if value is None:
        return None
    if path in {"invoice_date", "bookkeeping_datetime"}:
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        text = str(value)
        parsed = parse_current_date(text)
        if parsed is None:
            try:
                parsed = datetime.fromisoformat(text).date()
            except ValueError as error:
                raise ValueError("Invalid reference date") from error
        return parsed.isoformat()
    if path in AMOUNT_FIELDS:
        result = parse_amount(str(value))
        if result is None or not result.is_finite():
            raise ValueError("Invalid reference amount")
        return Decimal(result)
    if not isinstance(value, str):
        raise ValueError("Identifiers and text must preserve their original string type")
    return value


def merge_references(sources):
    fields = {}
    for path in FIELDS:
        candidates = []
        for source in sources:
            if source.get("label_type") == "confirmed_incorrect":
                continue
            item = source.get("fields", {}).get(path)
            if not isinstance(item, dict) or item.get("state") not in {"present", "absent"}:
                continue
            try:
                value = canonical_value(path, item.get("value"))
            except (ValueError, TypeError):
                continue
            if item["state"] == "absent" and value is not None:
                continue
            if item["state"] == "present" and value is None:
                continue
            snapshot = hashlib.sha256(
                json.dumps(
                    {
                        "fields": source.get("fields"),
                        "actor": source.get("actor_id"),
                        "schema": source.get("schema_version"),
                    },
                    sort_keys=True,
                    default=str,
                ).encode()
            ).hexdigest()
            candidates.append(
                {"id": source["id"], "kind": source["kind"], "value": value, "snapshot": snapshot}
            )
        human = [item for item in candidates if item["kind"] in HUMAN_KINDS]
        values = {item["value"] for item in human}
        ai_values = {item["value"] for item in candidates if item["kind"] == "ai"}
        status = (
            "confirmed"
            if len(values) == 1
            else "conflict"
            if values
            else ("ai_only" if candidates else "missing")
        )
        fields[path] = {
            "status": status,
            "scorable": status == "confirmed",
            "value": next(iter(values)) if status == "confirmed" else None,
            "ai_comparable": status == "ai_only" and len(ai_values) == 1,
            "ai_value": next(iter(ai_values)) if len(ai_values) == 1 else None,
            "sources": [
                {"id": item["id"], "kind": item["kind"], "snapshot": item["snapshot"]}
                for item in candidates
            ],
        }
    return {"fields": fields}


def reference_summary(references):
    return {
        path: {key: item[key] for key in ("status", "scorable", "sources")}
        for path, item in references["fields"].items()
    }


def score_fields(invoice, references, decisions):
    routes = {item.get("field_path"): item.get("route") for item in decisions}
    judgments = {}
    for path in FIELDS:
        reference = references["fields"][path]
        correct = None
        ai_correct = None
        if reference["scorable"]:
            try:
                correct = (
                    path in invoice and canonical_value(path, invoice[path]) == reference["value"]
                )
            except (ValueError, TypeError):
                correct = False
        if reference["ai_comparable"]:
            try:
                ai_correct = (
                    path in invoice
                    and canonical_value(path, invoice[path]) == reference["ai_value"]
                )
            except (ValueError, TypeError):
                ai_correct = False
        spacing_only = (
            correct is False
            and isinstance(invoice.get(path), str)
            and isinstance(reference["value"], str)
            and _HYPHEN_SPACING.sub("-", invoice[path])
            == _HYPHEN_SPACING.sub("-", reference["value"])
        )
        format_compatible = spacing_only and path in FORMAT_COMPATIBLE_FIELDS
        semantic_null = (
            correct is False
            and path in invoice
            and equivalent_null_values(invoice[path], reference["value"])
        )
        business_correct = (
            (correct or format_compatible or semantic_null) if correct is not None else None
        )
        judgments[path] = {
            "scorable": reference["scorable"],
            "correct": correct,
            "ai_diagnostic_correct": ai_correct,
            "auto_accepted": routes[path] == "accepted" if path in routes else None,
            "review_required": routes[path] == "review_required" if path in routes else None,
            "reference_status": reference["status"],
            "hyphen_spacing_only_difference": spacing_only,
            "business_correct": business_correct,
            "semantic_null_equivalent": semantic_null,
            "difference_kind": (
                "unscored"
                if correct is None
                else "exact"
                if correct
                else "hyphen_spacing"
                if format_compatible
                else "semantic_null"
                if semantic_null
                else "content"
            ),
        }
    return {
        "scoring_policy": SCORING_POLICY_VERSION,
        "fields": judgments,
        "scorable_fields": sum(item["scorable"] for item in judgments.values()),
        "unscored_fields": sum(not item["scorable"] for item in judgments.values()),
        "correct_fields": sum(item["correct"] is True for item in judgments.values()),
        "wrong_auto_passes": sum(
            item["correct"] is False and item["auto_accepted"] is True
            for item in judgments.values()
        ),
        "business_correct_fields": sum(
            item["business_correct"] is True for item in judgments.values()
        ),
        "format_difference_fields": sum(
            item["difference_kind"] == "hyphen_spacing" for item in judgments.values()
        ),
        "semantic_difference_fields": sum(
            item["difference_kind"] == "semantic_null" for item in judgments.values()
        ),
        "business_wrong_auto_passes": sum(
            item["business_correct"] is False and item["auto_accepted"] is True
            for item in judgments.values()
        ),
        "unknown_routes": sum(item["auto_accepted"] is None for item in judgments.values()),
        "ai_diagnostic_fields": sum(
            item["ai_diagnostic_correct"] is not None for item in judgments.values()
        ),
    }


def blocked_submission(case):
    return bool(case.get("run_id")) or case.get("state") != "planned"


def can_recheck_preflight(state):
    return (state.get("blocked") or {}).get("code") == "preflight_failed" and all(
        case.get("state") == "planned" and not case.get("run_id") for case in state["cases"]
    )


def can_reconcile_read(state):
    blocked = state.get("blocked") or {}
    if blocked.get("error_type") == "AutomaticSnapshotUnavailable":
        return False
    if blocked.get("code") not in {
        "RemoteProtocolError",
        "ReadError",
        "ReadTimeout",
        "ConnectError",
        "ResultPending",
        "ProbeFailure",
    }:
        return False
    return any(
        case["id"] == blocked.get("sample")
        and case.get("run_id")
        and case.get("server_status") != "failed"
        for case in state["cases"]
    )


def choose_pilot(cases):
    ordered = sorted(cases, key=lambda c: (-c.get("human_fields", 0), c["checksum"]))
    selected = []

    def add(case):
        if case and case["id"] not in selected and len(selected) < 5:
            selected.append(case["id"])

    add(next((c for c in ordered if c.get("has_gold5")), None))
    groups = {c.get("template_group") for c in cases if c["id"] in selected}
    for case in ordered:
        if len(selected) >= 3:
            break
        group = case.get("template_group")
        if case.get("human_fields") and group not in groups:
            add(case)
            groups.add(group)
    add(min(cases, key=lambda c: (c["width"] * c["height"], c["checksum"])))
    add(next((c for c in ordered if c.get("mode") == "RGBA"), None))
    for case in ordered:
        add(case)
    return selected
