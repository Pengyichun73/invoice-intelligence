"""Deterministic, value-free paired benefit and scenario scoring."""

import json
import math
from collections import Counter, defaultdict
from collections.abc import Sequence
from hashlib import sha256
from typing import Any

from invoice_intelligence.domain.invoice import InvoiceExtraction

VARIANTS = frozenset({"vision", "vision_ocr", "vision_ocr_memory"})
VERSION_KEYS = (
    "schema_version",
    "model_version",
    "prompt_version",
    "catalog_version",
    "index_version",
)
FIELD_PATHS = frozenset(InvoiceExtraction.model_fields)
MIN_PAIRED_CASES = 3
MIN_TEMPLATE_GROUPS = 3
MAX_P95_EXTRA_MS = 30_000


def summarize_paired_judgments(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Reject incomplete pairs before calculating any benefit claim."""

    cases: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for row in rows:
        case_id, variant = row.get("case_id"), row.get("variant")
        if not isinstance(case_id, str) or not case_id:
            raise ValueError("Paired judgment has no case identifier")
        if variant not in VARIANTS or variant in cases[case_id]:
            raise ValueError("Paired judgment has a repeated or invalid variant")
        if row.get("gold_complete") is not True:
            raise ValueError("Paired judgment lacks frozen independent gold")
        if type(row.get("ocr_healthy")) is not bool:
            raise ValueError("Paired judgment has an invalid OCR availability marker")
        if type(row.get("index_source_overlap")) is not bool:
            raise ValueError("Paired judgment has an invalid index overlap marker")
        fields = row.get("fields")
        if not isinstance(fields, dict) or set(fields) != FIELD_PATHS:
            raise ValueError("Paired judgment requires every current Schema field")
        for judgment in fields.values():
            if (
                not isinstance(judgment, dict)
                or any(
                    type(judgment.get(key)) is not bool
                    for key in ("correct", "scorable", "review_required", "auto_accepted")
                )
                or judgment["review_required"] == judgment["auto_accepted"]
            ):
                raise ValueError("Paired judgment has an invalid field decision")
            if not judgment["scorable"] and judgment["correct"]:
                raise ValueError("Unreadable gold field cannot be scored correct")
        elapsed = row.get("elapsed_ms")
        if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)):
            raise ValueError("Paired judgment requires a finite elapsed time")
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError("Paired judgment requires a finite elapsed time")
        for key in ("document_checksum", "template_group", *VERSION_KEYS):
            if not isinstance(row.get(key), str) or not row[key]:
                raise ValueError(f"Paired judgment lacks {key}")
        cases[case_id][variant] = row
    if not cases:
        raise ValueError("Paired judgment dataset is empty")

    checksums: set[str] = set()
    templates: Counter[str] = Counter()
    all_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    overlap_case_count = 0
    version_bindings: dict[str, str] | None = None
    for variants in cases.values():
        if set(variants) != VARIANTS:
            raise ValueError("Every case requires all three variants")
        if variants["vision_ocr"]["ocr_healthy"] != variants["vision_ocr_memory"]["ocr_healthy"]:
            raise ValueError("Paired variants have inconsistent OCR availability")
        reference = variants["vision"]
        checksum = reference["document_checksum"]
        if checksum in checksums:
            raise ValueError("Paired dataset contains repeated document bytes")
        checksums.add(checksum)
        templates[reference["template_group"]] += 1
        overlap_case_count += int(reference["index_source_overlap"])
        bindings = {key: reference[key] for key in VERSION_KEYS}
        if version_bindings is None:
            version_bindings = bindings
        elif version_bindings != bindings:
            raise ValueError("Paired cases have inconsistent runtime versions")
        for row in variants.values():
            if (
                any(
                    row[key] != reference[key]
                    for key in ("document_checksum", "template_group", *VERSION_KEYS)
                )
                or any(
                    row["fields"][path]["scorable"] != reference["fields"][path]["scorable"]
                    for path in FIELD_PATHS
                )
                or row["index_source_overlap"] != reference["index_source_overlap"]
            ):
                raise ValueError("Paired variants have inconsistent source bindings")
        all_pairs.append((variants["vision_ocr"], variants["vision_ocr_memory"]))

    sample_coverage = len(cases) >= MIN_PAIRED_CASES and len(templates) >= MIN_TEMPLATE_GROUPS
    coverage = sample_coverage and overlap_case_count == 0
    metrics = _score(all_pairs, None, coverage=coverage, minimum_cases=MIN_PAIRED_CASES)
    funnel_keys = (
        "approved_rule_fields",
        "current_region_fields",
        "retrieved_case_fields",
        "focused_fields",
        "reread_attempted_fields",
        "reread_applied_fields",
    )
    funnels = [memory["funnel"] for _, memory in all_pairs if memory.get("funnel")]
    funnel_counts = (
        {key: sum(item[key] for item in funnels) for key in funnel_keys} if funnels else None
    )
    if funnel_counts is not None and any("retrieval_candidate_fields" in item for item in funnels):
        funnel_counts["retrieval_candidate_fields"] = sum(
            item.get("retrieval_candidate_fields", 0) for item in funnels
        )
    if funnel_counts is not None:
        for key in ("pattern_ranking_applied_fields", "pattern_scoring_applied_fields"):
            funnel_counts[key] = sum(item.get(key, 0) for item in funnels)
    skip_reason_counts = (
        dict(sorted(Counter(item["skip_reason"] for item in funnels).items())) if funnels else None
    )
    scenarios: list[dict[str, Any]] = []
    for field_path in sorted(FIELD_PATHS):
        item = _score(all_pairs, field_path, coverage=coverage, minimum_cases=MIN_PAIRED_CASES)
        rule_counts = Counter(
            rule
            for _, memory in all_pairs
            for rule in memory["fields"][field_path].get("failed_rules", ())
        )
        scenarios.append(
            {
                "dimension": "field_path",
                "value": field_path,
                "field_path": field_path,
                "sample_count": item["scored_case_count"],
                **item,
                "failed_rule_counts": dict(sorted(rule_counts.items())),
                "ocr_outcome_counts": dict(
                    sorted(
                        Counter(
                            memory["fields"][field_path].get("ocr_outcome", "not_recorded")
                            for _, memory in all_pairs
                        ).items()
                    )
                ),
                "ocr_reason_counts": dict(
                    sorted(
                        Counter(
                            code
                            for _, memory in all_pairs
                            for code in memory["fields"][field_path].get("ocr_reason_codes", ())
                        ).items()
                    )
                ),
                "binding_reason_counts": dict(
                    sorted(
                        Counter(
                            code
                            for _, memory in all_pairs
                            for code in memory["fields"][field_path].get("binding_reason_codes", ())
                        ).items()
                    )
                ),
                "unaccepted_binding_count": sum(
                    memory["fields"][field_path].get("unaccepted_binding_count", 0)
                    for _, memory in all_pairs
                ),
                "same_page_unaccepted_count": sum(
                    memory["fields"][field_path].get("same_page_unaccepted_count", 0)
                    for _, memory in all_pairs
                ),
                "ocr_binding_status_counts": dict(
                    sorted(
                        Counter(
                            memory["fields"][field_path].get("ocr_binding_status", "not_recorded")
                            for _, memory in all_pairs
                        ).items()
                    )
                ),
                "reread_eligibility_reason_counts": dict(
                    sorted(
                        Counter(
                            memory["fields"][field_path].get(
                                "reread_eligibility_reason",
                                "not_recorded",
                            )
                            for _, memory in all_pairs
                        ).items()
                    )
                ),
                "region_reread_applied_count": sum(
                    memory["fields"][field_path].get("region_reread_applied", False)
                    for _, memory in all_pairs
                ),
                "region_reread_attempted_count": sum(
                    memory["fields"][field_path].get("region_reread_attempted", False)
                    for _, memory in all_pairs
                ),
            }
        )
    for template in sorted(templates):
        pairs = [pair for pair in all_pairs if pair[0]["template_group"] == template]
        item = _score(pairs, None, coverage=coverage, minimum_cases=1)
        scenarios.append(
            {
                "dimension": "template_group",
                "value": template,
                "field_path": None,
                "sample_count": len(pairs),
                **item,
            }
        )
    for dimension in ("image_quality", "ocr_status", "error_category"):
        values = sorted({str(before[dimension]) for before, _ in all_pairs if dimension in before})
        for value in values:
            pairs = [pair for pair in all_pairs if pair[0].get(dimension) == value]
            item = _score(pairs, None, coverage=coverage, minimum_cases=2)
            scenarios.append(
                {
                    "dimension": dimension,
                    "value": value,
                    "field_path": None,
                    "sample_count": len(pairs),
                    **item,
                }
            )
    blockers: list[str] = []
    if not sample_coverage:
        blockers.append("paired_coverage_below_minimum")
    if overlap_case_count:
        blockers.append("indexed_gold_source_overlap")
    if len(cases) < MIN_PAIRED_CASES:
        blockers.append("paired_document_count_below_minimum")
    if len(templates) < MIN_TEMPLATE_GROUPS:
        blockers.append("template_group_count_below_minimum")
    if metrics["ocr_review_fields"] == 0:
        blockers.append("ocr_review_baseline_missing")
    elif metrics["review_reduction_vs_ocr"] < 0.20:
        blockers.append("review_reduction_below_minimum")
    if metrics["correct_field_delta"] < 0:
        blockers.append("correct_fields_regressed")
    if metrics["wrong_auto_passes"]:
        blockers.append("wrong_auto_passes_present")
    if metrics["unreadable_auto_accepts"]:
        blockers.append("unreadable_gold_auto_accepted")
    if metrics["p95_extra_ms"] > MAX_P95_EXTRA_MS:
        blockers.append("p95_extra_latency_exceeded")
    public_metrics = {
        key: metrics[key]
        for key in (
            "passed",
            "coverage_sufficient",
            "review_reduction_vs_ocr",
            "correct_field_delta",
            "wrong_auto_passes",
            "p95_extra_ms",
            "baseline_wrong_auto_passes",
            "new_wrong_auto_passes",
            "corrected_wrong_auto_passes",
            "baseline_correct_fields",
            "memory_correct_fields",
            "memory_review_fields",
        )
    }
    public_metrics["group_coverage_sufficient"] = len(templates) >= MIN_TEMPLATE_GROUPS
    public_metrics["flow_acceptance_passed"] = coverage
    public_metrics["flow_gate_version"] = "isolated-flow-v2-three-templates"
    public_metrics["diagnostic_only"] = overlap_case_count > 0
    public_metrics["indexed_source_overlap_case_count"] = overlap_case_count
    public_metrics["funnel_counts"] = funnel_counts
    public_metrics["skip_reason_counts"] = skip_reason_counts
    canonical = json.dumps(
        sorted(rows, key=lambda row: (row["case_id"], row["variant"])),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return {
        "dataset_digest": sha256(canonical.encode()).hexdigest(),
        "case_count": len(cases),
        "template_group_count": len(templates),
        "versions": version_bindings,
        "metrics": public_metrics,
        "scenarios": scenarios,
        "blocker_codes": blockers,
    }


def _score(
    pairs: Sequence[tuple[dict[str, Any], dict[str, Any]]],
    field_path: str | None,
    *,
    coverage: bool,
    minimum_cases: int,
) -> dict[str, Any]:
    ocr_reviews = 0
    memory_reviews = 0
    correct_delta = 0
    baseline_correct = 0
    memory_correct = 0
    wrong_auto = 0
    baseline_wrong_auto = 0
    new_wrong_auto = 0
    corrected_wrong_auto = 0
    unreadable_auto = 0
    scored_cases = 0
    extra_latencies: list[float] = []
    for ocr, memory in pairs:
        paths = (field_path,) if field_path is not None else sorted(FIELD_PATHS)
        if any(ocr["fields"][path]["scorable"] for path in paths):
            scored_cases += 1
        for path in paths:
            before, after = ocr["fields"][path], memory["fields"][path]
            if not before["scorable"]:
                unreadable_auto += int(after["auto_accepted"])
                continue
            baseline_correct += int(before["correct"])
            memory_correct += int(after["correct"])
            ocr_reviews += int(before["review_required"])
            memory_reviews += int(after["review_required"])
            correct_delta += int(after["correct"]) - int(before["correct"])
            wrong_auto += int(after["auto_accepted"] and not after["correct"])
            before_wrong = before["auto_accepted"] and not before["correct"]
            after_wrong = after["auto_accepted"] and not after["correct"]
            baseline_wrong_auto += int(before_wrong)
            new_wrong_auto += int(after_wrong and not before_wrong)
            corrected_wrong_auto += int(before_wrong and not after_wrong)
        extra_latencies.append(max(0.0, memory["elapsed_ms"] - ocr["elapsed_ms"]))
    reduction = (ocr_reviews - memory_reviews) / ocr_reviews if ocr_reviews else 0.0
    p95 = sorted(extra_latencies)[math.ceil(0.95 * len(extra_latencies)) - 1]
    enough = coverage and scored_cases >= minimum_cases
    return {
        "passed": bool(
            enough
            and ocr_reviews
            and reduction >= 0.20
            and correct_delta >= 0
            and wrong_auto == 0
            and unreadable_auto == 0
            and p95 <= MAX_P95_EXTRA_MS
        ),
        "coverage_sufficient": enough,
        "review_reduction_vs_ocr": round(reduction, 6),
        "correct_field_delta": correct_delta,
        "baseline_correct_fields": baseline_correct,
        "memory_correct_fields": memory_correct,
        "memory_review_fields": memory_reviews,
        "wrong_auto_passes": wrong_auto,
        "baseline_wrong_auto_passes": baseline_wrong_auto,
        "new_wrong_auto_passes": new_wrong_auto,
        "corrected_wrong_auto_passes": corrected_wrong_auto,
        "unreadable_auto_accepts": unreadable_auto,
        "scored_case_count": scored_cases,
        "p95_extra_ms": round(p95, 3),
        "ocr_review_fields": ocr_reviews,
    }
