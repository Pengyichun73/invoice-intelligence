"""离线A/B/C材料资格与保存判断回放；不组装业务容器或真实推理Provider。"""

import asyncio
import json
import os
from collections.abc import Mapping
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.qwen.client import QwenRequestBudget

FIELDS = frozenset(InvoiceExtraction.model_fields)
MODES = ("A", "B", "C")
PROVIDERS = frozenset({"vision", "ocr", "embedding", "reranker", "text"})
HUMAN_SOURCES = frozenset(
    {"frozen_gold", "review_corrected", "confirmed_correct", "local_confirmed"}
)
Ref = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,256}$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Artifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReferenceField(Artifact):
    state: Literal["present", "absent", "unreadable"]
    value_digest: Digest


class ReferenceClaim(Artifact):
    source_id: Ref
    source_kind: Literal[
        "frozen_gold",
        "review_corrected",
        "confirmed_correct",
        "local_confirmed",
        "ai_reference",
        "confirmed_incorrect",
    ]
    source_checksum: Digest
    document_checksum: Digest
    schema_version: Ref
    comparison_policy_version: Ref
    confirmed_by: Ref | None = None
    confirmed_at: AwareDatetime | None = None
    disputed: StrictBool = False
    conversion_ref: Ref | None = None
    conversion_checksum: Digest | None = None
    converted_schema_version: Literal["5.0.0"] | None = None
    fields: dict[str, ReferenceField]

    @field_validator("fields")
    @classmethod
    def known_fields(cls, value):
        if not set(value) <= FIELDS:
            raise ValueError("reference_fields_outside_schema")
        return value


class ABCCase(Artifact):
    case_id: Ref
    document_checksum: Digest
    origin_group: Ref | None = None
    template_group: Ref | None = None
    supplier_group: Ref | None = None
    references: tuple[ReferenceClaim, ...] = ()


class KnowledgeSource(Artifact):
    source_id: Ref
    document_checksum: Digest
    origin_group: Ref | None = None
    template_group: Ref | None = None
    supplier_group: Ref | None = None
    partition: Literal["knowledge", "training"]
    available_at: AwareDatetime


class CommonBinding(Artifact):
    schema_version: Literal["5.0.0"]
    model_version: Ref
    base_prompt_version: Ref
    preprocessing_checksum: Digest
    auxiliary_checksum: Digest
    validation_policy_version: Ref
    comparison_policy_version: Ref
    code_fingerprint: Digest
    vision_baseline_checksum: Digest


class ReleaseBinding(Artifact):
    object_id: Ref
    checksum: Digest
    published_at: AwareDatetime
    catalog_version: Ref
    semantic_index_version: Ref
    semantic_checksum: Digest
    index_version: Ref | None = None
    index_checksum: Digest | None = None


class ABCManifest(Artifact):
    contract_version: Literal["knowledge-abc-v1"]
    experiment_id: Ref
    tenant_id: Ref
    frozen_at: AwareDatetime
    common: CommonBinding
    field_release: ReleaseBinding
    case_release: ReleaseBinding
    knowledge_sources: tuple[KnowledgeSource, ...]
    cases: Annotated[tuple[ABCCase, ...], Field(min_length=1, max_length=1000)]
    max_mode_runs: Annotated[StrictInt, Field(ge=0)]
    provider_limits: dict[Literal["vision", "ocr", "embedding", "reranker", "text"], StrictInt]

    @model_validator(mode="after")
    def consistent(self):
        if len({item.case_id for item in self.cases}) != len(self.cases):
            raise ValueError("duplicate_case")
        if len({item.document_checksum for item in self.cases}) != len(self.cases):
            raise ValueError("duplicate_source_bytes")
        if len({item.source_id for item in self.knowledge_sources}) != len(self.knowledge_sources):
            raise ValueError("duplicate_knowledge_source")
        for case in self.cases:
            if len({item.source_id for item in case.references}) != len(case.references):
                raise ValueError("duplicate_reference_source")
        if (
            self.field_release.index_version is not None
            or self.field_release.index_checksum is not None
        ):
            raise ValueError("B_requires_field_only_binding")
        if self.case_release.index_version is None or self.case_release.index_checksum is None:
            raise ValueError("C_requires_paired_binding")
        keys = ("catalog_version", "semantic_index_version", "semantic_checksum")
        if any(getattr(self.field_release, key) != getattr(self.case_release, key) for key in keys):
            raise ValueError("B_C_field_binding_mismatch")
        if set(self.provider_limits) != PROVIDERS or any(
            value < 0 for value in self.provider_limits.values()
        ):
            raise ValueError("provider_limits_incomplete")
        return self


class Judgment(Artifact):
    correct: StrictBool | None
    review_required: StrictBool
    auto_accepted: StrictBool

    @model_validator(mode="after")
    def exclusive_route(self):
        if self.review_required == self.auto_accepted:
            raise ValueError("invalid_judgment_route")
        return self


class SavedJudgment(Artifact):
    case_id: Ref
    mode: Literal["A", "B", "C"]
    status: Literal["completed", "failed", "cancelled", "unknown"]
    execution_id: Ref
    document_checksum: Digest
    binding_digest: Digest
    reference_digest: Digest
    fields: dict[str, Judgment]

    @model_validator(mode="after")
    def known_fields(self):
        if not set(self.fields) <= FIELDS or (
            self.status == "completed" and set(self.fields) != FIELDS
        ):
            raise ValueError("saved_judgment_fields_incomplete")
        return self


def canonical_digest(value) -> str:
    return sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def build_plan(manifest: ABCManifest) -> dict:
    common = manifest.common.model_dump(mode="json")
    modes = []
    for mode in MODES:
        binding = {
            "mode": mode,
            "tenant_id": manifest.tenant_id,
            "experiment_id": manifest.experiment_id,
            "common": common,
            "field_release": manifest.field_release.model_dump(mode="json")
            if mode != "A"
            else None,
            "case_release": manifest.case_release.model_dump(mode="json") if mode == "C" else None,
        }
        modes.append({**binding, "binding_digest": canonical_digest(binding)})
    return {
        "contract_version": manifest.contract_version,
        "plan_digest": canonical_digest(manifest.model_dump(mode="json")),
        "modes": modes,
        "cases": [
            {
                "case_id": case.case_id,
                "document_checksum": case.document_checksum,
                "reference_digest": canonical_digest(
                    [item.model_dump(mode="json") for item in case.references]
                ),
            }
            for case in manifest.cases
        ],
    }


def reference_qualification(manifest: ABCManifest, case: ABCCase):
    qualified, reasons = [], {}
    for path in sorted(FIELDS):
        candidates = []
        excluded = []
        for reference in case.references:
            field = reference.fields.get(path)
            if field is None:
                continue
            reason = None
            if reference.source_kind not in HUMAN_SOURCES:
                reason = "non_human_or_rejected_reference"
            elif reference.disputed:
                reason = "reference_disputed"
            elif reference.document_checksum != case.document_checksum:
                reason = "reference_source_checksum_mismatch"
            elif not reference.confirmed_by or reference.confirmed_at is None:
                reason = "reference_confirmation_missing"
            elif reference.confirmed_at > manifest.frozen_at:
                reason = "reference_after_freeze"
            elif reference.comparison_policy_version != manifest.common.comparison_policy_version:
                reason = "reference_comparison_policy_mismatch"
            elif reference.schema_version != "5.0.0" and not (
                reference.converted_schema_version == "5.0.0"
                and reference.conversion_ref
                and reference.conversion_checksum
            ):
                reason = "legacy_reference_requires_explicit_conversion"
            elif field.state == "unreadable":
                reason = "reference_unreadable"
            if reason:
                excluded.append(reason)
            else:
                candidates.append((field.state, field.value_digest))
        if len(set(candidates)) > 1:
            reasons[path] = "reference_conflict"
        elif candidates and not any(item == "reference_disputed" for item in excluded):
            qualified.append(path)
        else:
            reasons[path] = (
                "reference_disputed"
                if "reference_disputed" in excluded
                else (excluded[0] if excluded else "reference_missing")
            )
    return qualified, reasons


def case_independence(manifest: ABCManifest, case: ABCCase):
    blockers, overlap = [], False
    unknown = not manifest.knowledge_sources or any(
        value is None for value in (case.origin_group, case.template_group, case.supplier_group)
    )
    same_template = False
    same_supplier = False
    for source in manifest.knowledge_sources:
        same_origin = bool(case.origin_group and source.origin_group == case.origin_group)
        same_bytes = source.document_checksum == case.document_checksum
        same_template |= bool(case.template_group and source.template_group == case.template_group)
        same_supplier |= bool(case.supplier_group and source.supplier_group == case.supplier_group)
        if source.partition == "training" and (
            same_bytes
            or same_origin
            or (case.template_group and source.template_group == case.template_group)
        ):
            blockers.append("training_source_overlap")
        if source.available_at > manifest.frozen_at:
            blockers.append("source_after_freeze")
        if same_bytes or same_origin:
            overlap = True
        unknown |= any(
            value is None
            for value in (
                source.origin_group,
                source.template_group,
                source.supplier_group,
            )
        )
    for release in (manifest.field_release, manifest.case_release):
        if release.published_at > manifest.frozen_at:
            blockers.append("release_after_freeze")
    for reference in case.references:
        if reference.source_kind in HUMAN_SOURCES:
            if reference.document_checksum != case.document_checksum:
                blockers.append("reference_source_checksum_mismatch")
            if reference.confirmed_at is not None and reference.confirmed_at > manifest.frozen_at:
                blockers.append("reference_after_freeze")
    independence = (
        "blocked"
        if blockers
        else "historical_overlap"
        if overlap
        else "unknown"
        if unknown
        else ("same_template_declared" if same_template else "unseen_template_declared")
    )
    return independence, sorted(set(blockers)), same_supplier


def preflight(manifest: ABCManifest) -> dict:
    plan = build_plan(manifest)
    cases = []
    for case in manifest.cases:
        qualified, reasons = reference_qualification(manifest, case)
        independence, blockers, supplier_overlap = case_independence(manifest, case)
        inventory = []
        for reference in case.references:
            source_fields, source_reasons = reference_qualification(
                manifest, case.model_copy(update={"references": (reference,)})
            )
            inventory.append(
                {
                    "source_id": reference.source_id,
                    "source_kind": reference.source_kind,
                    "source_checksum": reference.source_checksum,
                    "schema_version": reference.schema_version,
                    "conversion_ref": reference.conversion_ref,
                    "qualified_field_count": len(source_fields),
                    "exclusion_codes": sorted(set(source_reasons.values())),
                }
            )
        cases.append(
            {
                "case_id": case.case_id,
                "qualified_fields": qualified,
                "field_reasons": reasons,
                "independence": independence,
                "source_inventory": inventory,
                "supplier_overlap_declared": supplier_overlap,
                "blocker_codes": blockers,
                "complete_reference_in_manifest": len(qualified) == len(FIELDS),
            }
        )
    ready = all(case["qualified_fields"] and not case["blocker_codes"] for case in cases)
    return {
        "contract_version": manifest.contract_version,
        "plan_digest": plan["plan_digest"],
        "cases": cases,
        "reference_authority_verified": False,
        "local_summary_ready": ready,
        "status": "diagnostic_only" if ready else "blocked",
        "independence_evidence": "declared_metadata_only",
        "business_acceptance_passed": False,
        "external_provider_calls": 0,
        "official_scored_fields": 0,
    }


def row_matches(row: SavedJudgment, case: Mapping, mode: Mapping) -> bool:
    return (
        row.status == "completed"
        and row.case_id == case["case_id"]
        and row.mode == mode["mode"]
        and row.document_checksum == case["document_checksum"]
        and row.reference_digest == case["reference_digest"]
        and row.binding_digest == mode["binding_digest"]
    )


def summarize_saved(manifest: ABCManifest, rows: list[dict]) -> dict:
    plan, report = build_plan(manifest), preflight(manifest)
    parsed, invalid = [], False
    for raw in rows:
        try:
            parsed.append(SavedJudgment.model_validate(raw))
        except ValidationError:
            invalid = True
    expected_ids = {case.case_id for case in manifest.cases}
    invalid |= any(row.case_id not in expected_ids for row in parsed)
    pairs = {
        key: {
            "scored_fields": 0,
            "helpful_fields": 0,
            "harmful_fields": 0,
            "new_wrong_auto_fields": 0,
        }
        for key in ("A_to_B", "B_to_C")
    }
    comparable = 0
    # 独立性仅来自冻结清单声明，单列与历史重叠、分组未知的诊断结果。
    isolated_fields = {
        key: {path: dict(counts) for path in sorted(FIELDS)} for key, counts in pairs.items()
    }
    for case, qualification in zip(plan["cases"], report["cases"], strict=True):
        saved, reasons = {}, []
        for mode in plan["modes"]:
            matches = [
                row for row in parsed if row.case_id == case["case_id"] and row.mode == mode["mode"]
            ]
            if len(matches) != 1 or not row_matches(matches[0], case, mode):
                reasons.append("missing_or_incompatible_variant")
            else:
                saved[mode["mode"]] = matches[0]
        if invalid:
            reasons.append("invalid_saved_rows")
        if qualification["blocker_codes"]:
            reasons.extend(qualification["blocker_codes"])
        if not qualification["qualified_fields"]:
            reasons.append("no_qualified_reference_fields")
        if not reasons and not any(
            saved[left].fields[path].correct is not None
            and saved[right].fields[path].correct is not None
            for path in qualification["qualified_fields"]
            for left, right in (("A", "B"), ("B", "C"))
        ):
            reasons.append("no_comparable_field_judgments")
        qualification["comparison_blockers"] = sorted(set(reasons))
        if reasons:
            continue
        comparable += 1
        for before, after in (("A", "B"), ("B", "C")):
            counts = pairs[f"{before}_to_{after}"]
            for path in qualification["qualified_fields"]:
                left, right = saved[before].fields[path], saved[after].fields[path]
                if left.correct is None or right.correct is None:
                    continue
                destinations = [counts]
                if (
                    qualification["independence"] == "unseen_template_declared"
                    and not qualification["supplier_overlap_declared"]
                ):
                    destinations.append(isolated_fields[f"{before}_to_{after}"][path])
                for destination in destinations:
                    destination["scored_fields"] += 1
                    destination["helpful_fields"] += int(not left.correct and right.correct)
                    destination["harmful_fields"] += int(left.correct and not right.correct)
                    destination["new_wrong_auto_fields"] += int(
                        not right.correct and right.auto_accepted
                        and not (not left.correct and left.auto_accepted)
                    )
    return {
        **report,
        "comparable_case_count": comparable,
        "diagnostic_pairs": pairs,
        "declared_isolated_fields": isolated_fields,
        "evidence_class": "local_export_diagnostic",
        "execution_metadata_authority_verified": False,
    }


class CheckpointConflict(ValueError):
    pass


def read_json(path: Path):
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("artifact_too_large")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


class LocalABCCheckpoint:
    """仅本地导出判断回放的原子产物，不写既有配对结果表或治理事实。"""

    def __init__(self, path: Path):
        self.path = path
        self.data = read_json(path) if path.exists() else None

    def initialize(self, plan, source_digest):
        # 必须取得单写者锁后重读，不能使用等待锁之前构造对象时的旧快照。
        exists = self.path.exists()
        self.data = read_json(self.path) if exists else None
        if not exists:
            self.data = {
                "plan_digest": plan["plan_digest"],
                "source_digest": source_digest,
                "completed": {},
                "pending": None,
                "started_count": 0,
            }
        expected = {f"{case['case_id']}:{mode}" for case in plan["cases"] for mode in MODES}
        if (
            not isinstance(self.data, dict)
            or set(self.data)
            != {"plan_digest", "source_digest", "completed", "pending", "started_count"}
            or self.data.get("plan_digest") != plan["plan_digest"]
            or self.data.get("source_digest") != source_digest
            or not isinstance(self.data.get("completed"), dict)
            or not set(self.data["completed"]) <= expected
            or self.data.get("pending") is not None
            or type(self.data.get("started_count")) is not int
            or self.data["started_count"] != len(self.data["completed"])
        ):
            raise CheckpointConflict("checkpoint_incompatible_or_result_unknown")

    @contextmanager
    def exclusive(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_name(self.path.name + ".lock")
        owner = uuid4().hex
        try:
            with lock.open("x", encoding="utf-8") as stream:
                stream.write(owner)
        except FileExistsError as exc:
            raise CheckpointConflict("checkpoint_in_use_or_interrupted") from exc
        try:
            yield
        finally:
            if lock.read_text(encoding="utf-8") == owner:
                lock.unlink()
            else:
                raise CheckpointConflict("checkpoint_lock_changed")

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + f".{uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                json.dump(self.data, stream, sort_keys=True, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def begin(self, key):
        self.data["pending"] = key
        self.data["started_count"] += 1
        self.save()

    def complete(self, key, row):
        if self.data["pending"] != key:
            raise CheckpointConflict("checkpoint_target_changed")
        self.data["completed"][key] = row
        self.data["pending"] = None
        self.save()


class SavedJudgmentAdapter:
    """仅读取已保存判断，不具备推理或业务写入能力。"""

    def __init__(self, rows: list[dict]):
        self.rows = [SavedJudgment.model_validate(row) for row in rows]
        self.read_count = 0

    async def read(self, case, mode):
        self.read_count += 1
        matches = [
            row for row in self.rows if row.case_id == case["case_id"] and row.mode == mode["mode"]
        ]
        if len(matches) != 1 or not row_matches(matches[0], case, mode):
            raise CheckpointConflict("saved_variant_missing_or_incompatible")
        return matches[0].model_dump(mode="json")


async def run_saved(
    manifest: ABCManifest,
    adapter: SavedJudgmentAdapter,
    checkpoint: LocalABCCheckpoint,
    *,
    stop: asyncio.Event | None = None,
) -> dict:
    # 不让调用者在await期间修改嵌套字段，形成半新半旧的实验绑定。
    manifest = ABCManifest.model_validate_json(manifest.model_dump_json())
    plan, qualification = build_plan(manifest), preflight(manifest)
    if any(
        case["blocker_codes"] or not case["qualified_fields"] for case in qualification["cases"]
    ):
        return {
            **qualification,
            "status": "blocked",
            "logical_mode_starts": 0,
            "new_mode_starts": 0,
        }
    with checkpoint.exclusive():
        return await _run_saved_locked(manifest, adapter, checkpoint, plan, qualification, stop)


async def _run_saved_locked(manifest, adapter, checkpoint, plan, qualification, stop):
    source_rows = [
        SavedJudgment.model_validate(row.model_dump(mode="json")) for row in adapter.rows
    ]
    raw_sources = [row.model_dump(mode="json") for row in source_rows]
    source_digest = canonical_digest(
        sorted(raw_sources, key=lambda row: (row["case_id"], row["mode"]))
    )
    expected_rows = {
        f"{row.case_id}:{row.mode}": canonical_digest(raw)
        for row, raw in zip(source_rows, raw_sources, strict=True)
    }
    expected_keys = {f"{case['case_id']}:{mode}" for case in plan["cases"] for mode in MODES}
    if len(expected_rows) != len(raw_sources) or set(expected_rows) != expected_keys:
        raise CheckpointConflict("saved_variants_missing_repeated_or_outside_scope")
    source_lookup = {(row.case_id, row.mode): row for row in source_rows}
    if any(
        not row_matches(source_lookup[(case["case_id"], mode["mode"])], case, mode)
        for case in plan["cases"]
        for mode in plan["modes"]
    ):
        raise CheckpointConflict("saved_variant_binding_changed")
    checkpoint.initialize(plan, source_digest)
    if manifest.max_mode_runs == 0:
        return {
            **qualification,
            "status": "budget_exhausted",
            "logical_mode_starts": 0,
            "new_mode_starts": 0,
        }
    # 复用现有有限计数器；这里计逻辑模式读取，绝不伪称实际Provider发送预算。
    budget = QwenRequestBudget(manifest.max_mode_runs, identity=plan["plan_digest"])
    budget.used = checkpoint.data["started_count"]
    initial_starts = budget.used
    for case in plan["cases"]:
        for mode in plan["modes"]:
            key = f"{case['case_id']}:{mode['mode']}"
            existing = checkpoint.data["completed"].get(key)
            if existing is not None:
                if (
                    not row_matches(SavedJudgment.model_validate(existing), case, mode)
                    or canonical_digest(existing) != expected_rows[key]
                ):
                    raise CheckpointConflict("checkpoint_variant_binding_changed")
                continue
            if stop is not None and stop.is_set():
                return {
                    **qualification,
                    "status": "cancelled",
                    "logical_mode_starts": budget.used,
                    "new_mode_starts": budget.used - initial_starts,
                }
            if not budget.consume():
                return {
                    **qualification,
                    "status": "budget_exhausted",
                    "logical_mode_starts": budget.used,
                    "new_mode_starts": budget.used - initial_starts,
                }
            checkpoint.begin(key)
            row = await adapter.read(deepcopy(case), deepcopy(mode))
            if (
                not row_matches(SavedJudgment.model_validate(row), case, mode)
                or canonical_digest(row) != expected_rows[key]
            ):
                raise CheckpointConflict("adapter_variant_binding_changed")
            checkpoint.complete(key, row)
            await asyncio.sleep(0)
    report = summarize_saved(manifest, list(checkpoint.data["completed"].values()))
    return {
        **report,
        "status": "completed",
        "logical_mode_starts": budget.used,
        "new_mode_starts": budget.used - initial_starts,
        "saved_rows_digest": source_digest,
    }


def pending_call_plan(manifest: ABCManifest, *, level: Literal["L2", "L3"]) -> dict:
    qualification = preflight(manifest)
    report = {
        **qualification,
        "status": "awaiting_authorization" if qualification["local_summary_ready"] else "blocked",
        "level": level,
        "can_execute": False,
        "live_adapter_implemented": False,
        "estimated_total_cost": None,
        "approved_cost_limit": None,
        "live_retry_policy_bound": False,
        "required_gates": [
            "trusted_reference_and_release_verification",
            "fixed_source_and_bindings",
            "explicit_provider_budget_and_cost_approval",
        ],
        "provider_plan": {
            name: {
                "estimated_min": None,
                "send_cap": cap,
                "basis": "declared_cap_not_a_cost_estimate",
            }
            for name, cap in sorted(manifest.provider_limits.items())
        },
    }
    if level == "L2":
        report["provider_plan"]["vision"] = {
            "estimated_min": 0,
            "send_cap": 0,
            "basis": "frozen_visual_baseline",
        }
        report["provider_plan"]["ocr"] = {
            "estimated_min": 0,
            "send_cap": 0,
            "basis": "frozen_auxiliary_evidence",
        }
    return report
