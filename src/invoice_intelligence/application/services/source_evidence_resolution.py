"""从保存观察选择唯一来源；不赋予关联资格或改写历史状态。"""

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from invoice_intelligence.application.services.field_association_contract import (
    semantic_context_from_state,
    semantic_context_to_state,
)
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.examples import ReviewedExample
from invoice_intelligence.domain.field_semantics import compact_field_label
from invoice_intelligence.domain.temporal import parse_current_datetime
from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name


def approved_source_label(link: dict[str, Any], approved_labels: set[str]) -> str | None:
    raw = link.get("observed_label")
    if isinstance(raw, str) and compact_field_label(raw) in approved_labels:
        return raw
    context = semantic_context_from_state(link.get("semantic_context"))
    if context is None or context.reason_codes or not context.components:
        return None
    if any(not component.verified for component in context.components):
        return None
    terminal = context.components[-1]
    if (
        terminal.kind != "label"
        or list(terminal.bounding_box) != link.get("bounding_box")
        or not isinstance(raw, str)
        or compact_field_label(terminal.text) != compact_field_label(raw)
    ):
        return None
    scopes = {
        candidate.get("source_scope")
        for candidate in link.get("association_candidates", [])
        if isinstance(candidate, dict)
        and candidate.get("value_box") == link.get("current_value_box")
    }
    if scopes != {terminal.source_scope}:
        return None
    return (
        context.display_label
        if compact_field_label(context.display_label) in approved_labels
        else None
    )


def reviewed_value_matches(example: ReviewedExample, value: object) -> bool:
    if example.reviewed_value is None or not isinstance(value, str):
        return False
    expected = str(example.reviewed_value)
    if example.field_path in AMOUNT_FIELDS:
        parsed = parse_amount(value)
        return parsed is not None and parsed == parse_amount(expected)
    if example.field_path in {"invoice_date", "bookkeeping_datetime"}:
        day = parse_current_datetime(value)
        return day is not None and day == parse_current_datetime(expected)
    if example.field_path in PARTY_NAME_FIELDS:
        return comparable_party_name(value) == comparable_party_name(expected)
    return value == expected


def belongs_to_field(link: dict[str, Any], path: str) -> bool:
    decision = link.get("binding_decision")
    return bool(
        isinstance(decision, dict)
        and decision.get("selected_canonical_field_path") == path
        or path in link.get("candidate_field_paths", [])
        or any(
            isinstance(c, dict) and c.get("field_path") == path
            for c in link.get("association_candidates", [])
        )
    )


@dataclass(frozen=True)
class SavedSourceSelection:
    link: dict[str, Any] | None
    observations: tuple[dict[str, Any], ...]
    reason_codes: tuple[str, ...] = ()
    duplicate_evidence_ids: tuple[str, ...] = ()


SOURCE_POLICY_VERSION = "source-resolution-v5-traceable-layout"


def saved_semantic_context(link: dict[str, Any], path: str) -> Any:
    """只展示唯一保存路径；不从目标字段名称补造区域或角色。"""
    raw = [
        link.get("semantic_context"),
        *(
            item.get("semantic_context")
            for item in link.get("association_candidates", [])
            if isinstance(item, dict) and item.get("field_path") == path
        ),
    ]
    contexts = {}
    for item in raw:
        if item is None:
            continue
        try:
            context = semantic_context_from_state(item)
        except (ValueError, TypeError):
            continue
        if context is not None:
            payload = semantic_context_to_state(context)
            contexts[source_snapshot_checksum(payload)] = payload
    return next(iter(contexts.values())) if len(contexts) == 1 else None


def observation_kind(link: dict[str, Any], path: str) -> str:
    decision = link.get("binding_decision") or {}
    if decision.get("selected_canonical_field_path") != path:
        return "search_candidate"
    if not link.get("current_value_box") or link.get("current_value_text") is None:
        return "label_only"
    return "value_claim" if decision.get("status") == "accepted" else "unverified_claim"


def normalized_source_value(path: str, value: object) -> object:
    """复用字段比较契约，不能用审核值决定重复观察。"""
    if not isinstance(value, str):
        return value
    if path in AMOUNT_FIELDS:
        parsed = parse_amount(value)
        if parsed is None:
            return value
        if parsed == 0:
            return "0"
        numeric = format(parsed, "f")
        return numeric.rstrip("0").rstrip(".") if "." in numeric else numeric
    if path in {"invoice_date", "bookkeeping_datetime"}:
        return parse_current_datetime(value) or value
    if path in PARTY_NAME_FIELDS:
        return comparable_party_name(value)
    return value


def duplicate_claim_key(link: dict[str, Any], path: str) -> str | None:
    candidates = [
        candidate
        for candidate in link.get("association_candidates", [])
        if isinstance(candidate, dict)
        and candidate.get("field_path") == path
        and candidate.get("value_box") == link.get("current_value_box")
        and candidate.get("value_text") == link.get("current_value_text")
    ]
    if (
        observation_kind(link, path) != "value_claim"
        or not link.get("association_verified")
        or link.get("current_value_unique") is not True
        or not link.get("document_id")
        or not link.get("page_number")
        or not link.get("bounding_box")
        or len(candidates) != 1
        or not candidates[0].get("source_scope")
        or link.get("role_conflicts")
    ):
        return None
    return source_snapshot_checksum(
        {
            "document": link["document_id"],
            "page": link["page_number"],
            "scope": candidates[0]["source_scope"],
            "label_box": link["bounding_box"],
            "label": compact_field_label(link.get("observed_label", "")),
            "value_box": link["current_value_box"],
            "value": str(normalized_source_value(path, link["current_value_text"])),
            "roles": link.get("role_support", []),
            "semantic_context": link.get("semantic_context"),
        }
    )


def same_saved_claim(left: dict[str, Any], right: dict[str, Any], path: str) -> bool:
    key = duplicate_claim_key(left, path)
    return bool(
        key
        and key == duplicate_claim_key(right, path)
        and left.get("evidence_id")
        and right.get("evidence_id")
        and left["evidence_id"] != right["evidence_id"]
    )


def source_snapshot_checksum(links: Any) -> str:
    return sha256(
        json.dumps(
            links, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        ).encode("utf-8")
    ).hexdigest()


def trace_source_conflicts(
    original: dict[str, Any], current: dict[str, Any], path: str
) -> tuple[tuple[str, ...], dict[str, Any]]:
    """冲突必须有直接来源主张；无法恢复引用时关闭资格而不声称真冲突。"""
    comparisons = [
        item
        for item in original.get("ocr_comparisons", [])
        if isinstance(item, dict)
        and item.get("canonical_field_path") == path
        and (item.get("conflicting_sources") or item.get("outcome") == "conflicting")
    ]
    if not comparisons:
        return (), {"status": "not_recorded", "claims": []}
    named = {str(name) for item in comparisons for name in item.get("conflicting_sources", [])}
    claims = []
    for stage, payload in (("original", original), ("current", current)):
        for link in payload.get("field_binding_evidence", []):
            if not isinstance(link, dict) or duplicate_claim_key(link, path) is None:
                continue
            scopes = {
                candidate.get("source_scope")
                for candidate in link.get("association_candidates", [])
                if candidate.get("field_path") == path
                and candidate.get("value_box") == link.get("current_value_box")
            }
            sources = scopes | {link.get("current_value_source")}
            covered = sorted(
                name
                for name in named
                if name != "visual"
                and any(source == name or source == "ocr:" + name for source in sources)
            )
            if covered:
                claims.append(
                    {
                        "stage": stage,
                        "evidence_id": link.get("evidence_id"),
                        "source_references": covered,
                        "page_number": link.get("page_number"),
                        "label_box": link.get("bounding_box"),
                        "value_box": link.get("current_value_box"),
                        "value_checksum": source_snapshot_checksum(
                            str(normalized_source_value(path, link["current_value_text"]))
                        ),
                    }
                )
        for index, item in enumerate(payload.get("field_evidence", [])):
            if (
                not isinstance(item, dict)
                or item.get("field_path") != path
                or item.get("source") != "visual"
                or "visual" not in named
                or item.get("readability") != "readable"
                or item.get("ambiguous")
                or not item.get("candidate_values")
            ):
                continue
            for value in item["candidate_values"]:
                claims.append(
                    {
                        "stage": stage,
                        "field_evidence_index": index,
                        "source_references": ["visual"],
                        "value_checksum": source_snapshot_checksum(
                            str(normalized_source_value(path, value))
                        ),
                    }
                )
    checksums = {claim["value_checksum"] for claim in claims}
    covered = {name for claim in claims for name in claim["source_references"]}
    if len(covered) >= 2 and len(checksums) > 1:
        status, reasons = "confirmed_conflict", ("reviewed_source.source_conflict",)
    elif len(named) >= 2 and named <= covered and len(checksums) == 1:
        status, reasons = "equivalent_saved_claims", ()
    else:
        status, reasons = "untraceable_conflict", ("reviewed_source.source_conflict_unresolved",)
    return reasons, {
        "status": status,
        "comparison_checksum": source_snapshot_checksum(comparisons),
        "named_sources": sorted(named),
        "claims": claims,
    }


def select_revision_source(
    example: ReviewedExample,
    links: list[Any],
    revision: dict[str, Any] | None,
    approved_labels: set[str] | None = None,
) -> SavedSourceSelection:
    selection = select_saved_source(example, links, approved_labels=approved_labels)
    if revision is None:
        return selection
    matches = [
        item
        for item in links
        if isinstance(item, dict) and item.get("evidence_id") == revision.get("evidence_id")
    ]
    if len(matches) != 1:
        return SavedSourceSelection(
            None, selection.observations, ("source.revision_observation_missing",)
        )
    return SavedSourceSelection(matches[0], selection.observations)


def select_saved_source(
    example: ReviewedExample,
    links: list[Any],
    *,
    approved_labels: set[str] | None = None,
) -> SavedSourceSelection:
    related = tuple(
        item
        for item in links
        if isinstance(item, dict)
        and (
            belongs_to_field(item, example.field_path)
            or approved_labels is not None
            and approved_source_label(item, approved_labels) is not None
        )
    )
    selected = tuple(
        item
        for item in related
        if isinstance(item.get("binding_decision"), dict)
        and item["binding_decision"].get("selected_canonical_field_path") == example.field_path
    )
    claims = tuple(
        item for item in selected if observation_kind(item, example.field_path) == "value_claim"
    )
    # 即使审核值匹配其中之一，另一独立取值主张也不能被排序丢弃。
    if len(claims) > 1:
        ordered = sorted(claims, key=lambda item: str(item.get("evidence_id", "")))
        if all(same_saved_claim(ordered[0], item, example.field_path) for item in ordered[1:]):
            return SavedSourceSelection(
                ordered[0],
                related,
                duplicate_evidence_ids=tuple(str(item["evidence_id"]) for item in ordered),
            )
        return SavedSourceSelection(None, related, ("source.multiple_value_claims",))
    if len(claims) == 1:
        return SavedSourceSelection(claims[0], related)
    if len(selected) == 1:
        return SavedSourceSelection(selected[0], related)
    code = (
        "source.target_binding_missing"
        if related and not selected
        else "source.multiple_field_observations"
        if related
        else "source.field_evidence_missing"
    )
    return SavedSourceSelection(None, related, (code,))


def source_diagnostics(
    example: ReviewedExample,
    selection: SavedSourceSelection,
    reasons: tuple[str, ...],
    approved_labels: set[str] | None = None,
) -> dict[str, Any]:
    root = tuple(code for code in reasons if code != "source.pattern_unverified")
    steps = []
    if any(
        code in root
        for code in (
            "reviewed_source.label_not_approved",
            "reviewed_source.alias_context_missing",
            "reviewed_source.alias_context_invalid",
        )
    ):
        steps.append("review_label_governance")
    if any("conflict" in code or "shared" in code for code in root):
        steps.append("resolve_source_conflict")
    if any("scope" in code or "untraceable" in code or "reference" in code for code in root):
        steps.append("inspect_saved_structure")
    if any("mismatch" in code for code in root):
        steps.append("compare_reviewed_value")
    if "source.human_confirmation_required" in root:
        steps.append("confirm_source_reference")
    return {
        "version": "source-diagnostics-v2-structural-claims",
        "selection_basis": "duplicate_current_claim"
        if selection.duplicate_evidence_ids
        else "selected_target_observation"
        if selection.link
        else "source_not_selected",
        "duplicate_evidence_ids": list(selection.duplicate_evidence_ids),
        "primary_blocker": root[0] if root else None,
        "next_actions": steps or (["inspect_saved_evidence"] if root else []),
        "reviewed_value_reference": {
            "example_id": example.example_id,
            "fingerprint": example.fingerprint,
        },
        "observations": [
            {
                "evidence_id": item.get("evidence_id"),
                "observation_kind": observation_kind(item, example.field_path),
                "observed_label": item.get("observed_label"),
                "page_number": item.get("page_number"),
                "source_scope": item.get("source_scope"),
                "label_box": item.get("bounding_box"),
                "value_box": item.get("current_value_box"),
                "matches_reviewed_value": reviewed_value_matches(
                    example, item.get("current_value_text")
                ),
                "binding_status": item.get("binding_decision", {}).get("status"),
                "selected": item is selection.link,
                "selected_target_field": item.get("binding_decision", {}).get(
                    "selected_canonical_field_path"
                )
                == example.field_path,
                "approved_label": (
                    approved_source_label(item, approved_labels) is not None
                    if approved_labels is not None
                    else None
                ),
                "semantic_context": item.get("semantic_context"),
                "candidate_references": [
                    {k: c.get(k) for k in ("field_path", "source_scope", "value_box", "relation")}
                    for c in item.get("association_candidates", [])
                    if isinstance(c, dict)
                ],
            }
            for item in selection.observations
        ],
        "checks": [
            {
                "reason_code": code,
                "evidence_id": selection.link.get("evidence_id") if selection.link else None,
            }
            for code in root
        ],
    }
