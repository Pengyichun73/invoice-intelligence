"""新准确性门禁独立于旧评估，拒绝失效来源与错误自动通过。"""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.accuracy_publication import (
    CATALOG_POLICY_VERSION,
    POLICY_VERSION,
    AccuracyPublicationService,
)
from invoice_intelligence.domain.extraction import (
    EvidenceSource,
    ExtractionResult,
    FieldEvidence,
    Readability,
)
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction


@dataclass
class Pattern:
    label: str = "DN/CN"


class PublicationArtifacts(SimpleNamespace):
    """保留 AsyncMock 检查入口，并让签发后校验读取实际保存的接受记录。"""

    def __init__(self):
        super().__init__(
            load_pattern_index_manifest=AsyncMock(
                return_value=({"projection_checksum": "c" * 64}, "digest")
            ),
            load_isolated_run_stage=AsyncMock(),
        )
        self.saved = {}
        self.load_pattern_acceptance = AsyncMock(return_value=None, side_effect=self._load)
        self.store_pattern_acceptance = AsyncMock(side_effect=self._store)
        self.retain_publication_evidence = AsyncMock(return_value=1)

    async def _store(self, tenant, document, payload):
        reference = ("object", "d" * 64)
        self.saved[(tenant, *reference)] = deepcopy(payload)
        return reference

    async def _load(self, tenant, object_id, checksum):
        return deepcopy(
            self.saved.get((tenant, object_id, checksum), self.load_pattern_acceptance.return_value)
        )

    @contextmanager
    def publication_evidence_scope(self, tenant, *, recover_expired=False):
        yield SimpleNamespace(tenant_id=tenant, recover_expired=recover_expired)


@pytest.mark.asyncio
async def test_candidate_semantic_binding_requires_matching_signed_catalog():
    service = object.__new__(AccuracyPublicationService)
    binding = {
        "catalog_version": "new-catalog",
        "semantic_index_version": "new-index",
        "semantic_checksum": "a" * 64,
        "runtime_versions": {"schema_version": "5.0.0"},
        "paired_catalog_acceptance": {"object_id": "signed", "checksum": "b" * 64},
    }
    service.require_record = AsyncMock(return_value={"binding": deepcopy(binding)})
    service._semantics = SimpleNamespace(get_active_index_version=AsyncMock())
    await service.verify_memory_semantic_binding("tenant", binding)
    service._semantics.get_active_index_version.assert_not_awaited()
    for key in (
        "catalog_version",
        "semantic_index_version",
        "semantic_checksum",
        "runtime_versions",
    ):
        signed = deepcopy(binding)
        signed[key] = "changed"
        service.require_record.return_value = {"binding": signed}
        with pytest.raises(ResourceConflictError):
            await service.verify_memory_semantic_binding("tenant", binding)


@pytest.mark.asyncio
async def test_model_migration_cannot_authorize_an_unsigned_record():
    service, _ = fixture()
    with pytest.raises(ResourceConflictError, match="acceptance required"):
        await service.require_record(
            "tenant",
            {"object_id": "unsigned", "checksum": "a" * 64},
            "memory",
            allow_released_model_migration=True,
        )
    service._semantics.verified_index_digest.assert_not_awaited()


@pytest.mark.asyncio
async def test_released_model_migration_flag_reaches_nested_catalog_record():
    service = object.__new__(AccuracyPublicationService)
    service._runtime_versions = {}
    service._read_record = AsyncMock(return_value={"binding": {}})

    await service.require_record(
        "tenant",
        {"object_id": "catalog", "checksum": "a" * 64},
        "catalog",
        allow_released_model_migration=True,
    )

    service._read_record.assert_awaited_once_with(
        "tenant",
        {"object_id": "catalog", "checksum": "a" * 64},
        "catalog",
        index_version=None,
        require_active=False,
        allow_released_model_migration=True,
    )


def fixture():
    now = datetime.now(UTC)
    runtime = {"schema_version": "4.0.0", "strategy": POLICY_VERSION}
    pins = {
        "tenant_id": "tenant",
        "runtime_versions": runtime,
        "catalog_version": "catalog",
        "semantic_index_version": "semantic",
        "semantic_checksum": "a" * 64,
        "index_version": "patterns",
        "manifest_checksum": "b" * 64,
        "projection_checksum": "c" * 64,
    }
    artifacts = PublicationArtifacts()
    example = SimpleNamespace(
        example_id="example",
        run_id="source",
        field_path="is_seal",
        source_event_id="event",
        label_type=SimpleNamespace(value="confirmed_correct"),
    )
    document = SimpleNamespace(document_id="document", checksum="e" * 64)
    current = SimpleNamespace(
        identity=SimpleNamespace(document_id="document", run_id="run"),
        status=SimpleNamespace(value="pending_review"),
        created_at=now,
    )
    source = SimpleNamespace(created_at=now - timedelta(days=1))
    service = AccuracyPublicationService(
        artifacts=artifacts,
        semantics=SimpleNamespace(verified_index_digest=AsyncMock(return_value="a" * 64)),
        manifests=SimpleNamespace(
            require_ready=AsyncMock(
                return_value=SimpleNamespace(version="catalog", manifest_checksum="b" * 64)
            )
        ),
        examples=SimpleNamespace(get_eligible_by_ids=AsyncMock(return_value=(example,))),
        admissions=SimpleNamespace(
            get=AsyncMock(
                return_value=SimpleNamespace(
                    status=SimpleNamespace(value="approved"),
                    revision=3,
                    updated_at=now - timedelta(hours=1),
                )
            )
        ),
        pattern_source=SimpleNamespace(resolve_pattern=AsyncMock(return_value=Pattern())),
        queries=SimpleNamespace(
            get_document=AsyncMock(return_value=document),
            get_run=AsyncMock(
                side_effect=lambda run, tenant: source if run == "source" else current
            ),
        ),
        runtime_versions=runtime,
    )
    return service, pins


@pytest.mark.asyncio
async def test_pattern_ranking_policy_drift_rejected_before_index_reads():
    service, pins = fixture()
    with pytest.raises(ResourceConflictError, match="runtime changed"):
        await service.verify_pins("tenant", {**pins, "pattern_ranking_policy": "obsolete"})
    service._semantics.verified_index_digest.assert_not_awaited()


@pytest.mark.asyncio
async def test_signed_catalog_allows_only_approved_model_alias_without_general_migration():
    service, pins = fixture()
    published = {
        **pins["runtime_versions"],
        "vision_model": "qwen3.7-flash",
        "matching_model": "qwen3.7-flash",
    }
    service._runtime_versions = {
        **published,
        "vision_model": "qwen3.7-flash-2026-07-15",
        "matching_model": "qwen3.7-flash-2026-07-15",
    }
    await service.verify_pins("tenant", {**pins, "runtime_versions": published}, kind="catalog")
    service._runtime_versions["schema_version"] = "other"
    with pytest.raises(ResourceConflictError, match="runtime changed"):
        await service.verify_pins("tenant", {**pins, "runtime_versions": published}, kind="catalog")


@pytest.mark.asyncio
async def test_released_model_migration_keeps_non_model_pins_strict():
    service, pins = fixture()
    published_runtime = {
        "schema_version": "4.0.0",
        "strategy": POLICY_VERSION,
        "vision_model": "qwen3.8-max-0902",
        "matching_model": "qwen3.8-max-0902",
    }
    service._runtime_versions = {
        **published_runtime,
        "vision_model": "qwen3.7-flash",
        "matching_model": "qwen3.7-flash",
    }
    published = {**pins, "runtime_versions": published_runtime}
    with pytest.raises(ResourceConflictError, match="runtime changed"):
        await service.verify_pins("tenant", published)
    await service.verify_pins(
        "tenant",
        published,
        allow_released_model_migration=True,
    )
    service._runtime_versions["strategy"] = "changed-strategy"
    with pytest.raises(ResourceConflictError, match="runtime changed"):
        await service.verify_pins(
            "tenant",
            published,
            allow_released_model_migration=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_source_scan_is_bounded_ordered_and_never_returns_partial_facts(invalid):
    service, pins = fixture()
    template = service._examples.get_eligible_by_ids.return_value[0]
    examples = tuple(SimpleNamespace(**{**vars(template), "example_id": f"e{i}"}) for i in range(8))
    service._examples.get_eligible_by_ids.return_value = tuple(reversed(examples))
    active = peak = finished = 0

    async def resolve(example, **kwargs):
        nonlocal active, peak, finished
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return None if invalid and example.example_id == "e1" else Pattern()
        finally:
            active -= 1
            finished += 1

    service._source.resolve_pattern.side_effect = resolve
    ids = tuple(e.example_id for e in examples)
    if invalid:
        with pytest.raises(ResourceConflictError, match="source not qualified"):
            await service.source_facts("tenant", pins, ids)
        assert finished == 4
    else:
        facts = await service.source_facts("tenant", pins, ids)
        assert [fact["example_id"] for fact in facts] == list(ids)
        assert finished == 8
    assert peak == 4
    assert active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "baseline_accepted,has_ocr,reason",
    [
        (True, False, "baseline regressed"),
        (False, False, "automatic target missing"),
        (False, True, "automatic target missing"),
    ],
)
async def test_catalog_validation_human_value_cannot_prove_automatic_accuracy(
    baseline_accepted,
    has_ocr,
    reason,
):
    service, pins = fixture()
    pins.update(
        purpose="accuracy_validation",
        validation_kind="catalog",
        catalog_validation_version="catalog-validation-v1",
    )
    preview = {
        "tenant_id": "tenant",
        "targets": ["is_seal"],
        "binding": deepcopy(pins),
        "gold": {"document_id": "gold", "gold_checksum": "f" * 64},
    }
    pins["validation_preview_reference"] = {"object_id": "preview", "checksum": "a" * 64}
    service._artifacts.load_pattern_acceptance.return_value = preview
    service._queries.get_run.side_effect = None
    service._queries.get_run.return_value = SimpleNamespace(
        identity=SimpleNamespace(document_id="document", run_id="run"),
        status=SimpleNamespace(value="completed"),
    )
    values = dict.fromkeys(InvoiceExtraction.model_fields)
    values["is_seal"] = "DN"
    baseline = ExtractionResult(
        InvoiceExtraction.model_validate(values),
        (),
        (),
        raw_ocr_observations=(SimpleNamespace(),) if has_ocr else (),
    )
    final = ExtractionResult(
        baseline.invoice,
        (
            FieldEvidence(
                "is_seal",
                EvidenceSource.HUMAN_CORRECTION,
                1,
                ("DN",),
                Readability.READABLE,
                (),
            ),
        ),
        (),
    )
    stage = {"binding": pins, "run_id": "run", "document_id": "document", "extraction": {}}
    service._artifacts.load_isolated_run_stage.return_value = stage
    service._artifacts.has_isolated_run_stage = AsyncMock(return_value=False)
    service._artifacts.load_run_binding = AsyncMock(
        return_value=dict(stage, document_checksum="e" * 64),
    )
    service._queries.get_result = AsyncMock(
        return_value=SimpleNamespace(
            document_id="document",
            payload={"final": True},
        )
    )
    gold = {
        "document_checksum": "e" * 64,
        "gold_checksum": "f" * 64,
        "versions": {"schema_version": "4.0.0"},
        "fields": {key: {"value": value} for key, value in values.items()},
    }
    validator = SimpleNamespace(
        validate=lambda result: SimpleNamespace(
            field_decisions=(
                SimpleNamespace(
                    field_path="is_seal",
                    route=SimpleNamespace(
                        value="accepted" if result is final or baseline_accepted else "review",
                    ),
                ),
            )
        )
    )
    with pytest.raises(ResourceConflictError, match=reason):
        await service.issue(
            TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission)),
            run_id="run",
            gold_document_id="gold",
            targets=("is_seal",),
            kind="catalog",
            gold_service=SimpleNamespace(frozen_detail=AsyncMock(return_value=gold)),
            validator=validator,
            codec=SimpleNamespace(
                load=lambda payload, _: final if payload.get("final") else baseline
            ),
            expected_semantic_index_version="semantic",
        )
    service._artifacts.store_pattern_acceptance.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,reason",
    [
        ("none", None),
        ("no_application", "no actual memory application"),
        ("manual", "baseline regressed"),
        ("memory_regression", "baseline regressed"),
        ("wrong_value", "wrong automatic field"),
    ],
)
async def test_memory_entry_checks_actual_application_all_stages_and_final(change, reason):
    service, pins = fixture()
    pins.update(
        purpose="accuracy_validation",
        validation_kind="memory",
        memory_validation_version="memory-validation-v1",
        validation_targets="is_seal",
    )
    run = await service._queries.get_run("run", "tenant")
    run.status = SimpleNamespace(value="completed")

    async def active_semantic(tenant_id, schema_version):
        assert tenant_id == "tenant"
        assert schema_version == pins["runtime_versions"]["schema_version"]
        return SimpleNamespace(
            index_version=SimpleNamespace(value="semantic"),
            catalog_version=SimpleNamespace(value="catalog"),
        )

    service._semantics.get_active_index_version = AsyncMock(side_effect=active_semantic)
    service._manifests.source_report = AsyncMock(
        return_value={
            "items": [
                {"example_id": "example", "status": "eligible"},
            ]
        }
    )
    values = dict.fromkeys(InvoiceExtraction.model_fields)
    values["is_seal"] = "DN"
    baseline = ExtractionResult(InvoiceExtraction.model_validate(values), (), ())
    match = SimpleNamespace(
        field_path="is_seal",
        relation="equivalent",
        applied_to_scoring=False,
        applied_to_ranking=True,
        supporting_example_ids=("example",),
    )
    suggestion = ExtractionResult(
        baseline.invoice,
        (),
        (),
        field_binding_evidence=(
            SimpleNamespace(pattern_matches=() if change == "no_application" else (match,)),
        ),
    )
    memory = ExtractionResult(baseline.invoice, (), ())
    final = ExtractionResult(baseline.invoice, (), ())
    if change == "manual":
        final = ExtractionResult(
            baseline.invoice,
            (
                FieldEvidence(
                    "is_seal",
                    EvidenceSource.HUMAN_CORRECTION,
                    1,
                    ("DN",),
                    Readability.READABLE,
                    (),
                ),
            ),
            (),
        )
    if change == "wrong_value":
        final = ExtractionResult(baseline.invoice.model_copy(update={"is_seal": "CN"}), (), ())
    gold = {
        "document_checksum": "e" * 64,
        "gold_checksum": "f" * 64,
        "versions": {"schema_version": "4.0.0"},
        "fields": {key: {"value": value} for key, value in values.items()},
    }
    gold_service = SimpleNamespace(frozen_detail=AsyncMock(return_value=gold))
    service._gold_service = gold_service
    sources = await service.source_facts("tenant", pins, ("example",))
    preview = {
        "tenant_id": "tenant",
        "targets": ["is_seal"],
        "binding": deepcopy(pins),
        "source_facts": sources,
        "gold": {"document_id": "gold", "gold_checksum": "f" * 64, "document_checksum": "e" * 64},
    }
    pins["validation_preview_reference"] = {"object_id": "preview", "checksum": "a" * 64}

    def stage(name):
        return {
            "binding": pins,
            "run_id": "run",
            "document_id": "document",
            "extraction": {"stage": name},
        }

    service._artifacts.load_isolated_run_stage.side_effect = lambda *args: stage(args[-1])
    service._artifacts.load_pattern_acceptance.return_value = preview
    service._artifacts.load_run_binding = AsyncMock(
        return_value={
            "run_id": "run",
            "document_id": "document",
            "document_checksum": "e" * 64,
            "binding": pins,
        }
    )
    service._queries.get_result = AsyncMock(
        return_value=SimpleNamespace(
            document_id="document",
            payload={"stage": "final"},
        )
    )
    validator = SimpleNamespace(
        validate=lambda result: SimpleNamespace(
            field_decisions=(
                SimpleNamespace(
                    field_path="is_seal",
                    route=SimpleNamespace(
                        value="review"
                        if change == "memory_regression" and result is memory
                        else "accepted",
                    ),
                ),
            )
        )
    )
    codec = SimpleNamespace(
        load=lambda payload, _: {
            "baseline": baseline,
            "suggestion": suggestion,
            "memory": memory,
            "final": final,
        }[payload["stage"]]
    )
    kwargs = dict(
        run_id="run",
        gold_document_id="gold",
        targets=("is_seal",),
        kind="memory",
        gold_service=gold_service,
        validator=validator,
        codec=codec,
    )
    context = TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission))
    if reason:
        with pytest.raises(ResourceConflictError, match=reason):
            await service.issue(context, **kwargs)
        service._artifacts.store_pattern_acceptance.assert_not_awaited()
    else:
        reference = await service.issue(context, **kwargs)
        record = service._artifacts.store_pattern_acceptance.call_args.args[-1]
        assert record["version"] == "memory-accuracy-v3-final-result"
        assert set(record["evidence_checksums"]) == {"baseline", "memory", "suggestion", "final"}
        assert record["actual_mode"] == "shadow"
        service._artifacts.load_pattern_acceptance.side_effect = lambda tenant, obj, checksum: (
            preview if obj == "preview" else record
        )
        assert (
            await service.require_record(
                "tenant",
                reference,
                "memory",
                index_version="patterns",
            )
            == record
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("has_suggestion", [True, False])
@pytest.mark.parametrize(
    "change", ["none", "missing", "binding", "checksum", "wrong", "review", "index_binding"]
)
async def test_catalog_uses_persisted_final_without_memory_stage(change, has_suggestion):
    service, pins = fixture()
    pins.update(purpose="accuracy_validation", validation_kind="catalog")
    context = TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission))
    values = {field: None for field in InvoiceExtraction.model_fields}
    values["is_seal"] = "DN"
    result = ExtractionResult(InvoiceExtraction.model_validate(values), (), ())
    final_values = dict(values)
    if change == "wrong":
        final_values["is_seal"] = "CN"
    final = ExtractionResult(InvoiceExtraction.model_validate(final_values), (), ())
    stage = {"binding": pins, "run_id": "run", "document_id": "document", "extraction": {}}
    snapshot = dict(stage, document_checksum="e" * 64)
    if change == "binding":
        snapshot["binding"] = dict(pins, catalog_version="changed")
    if change == "checksum":
        snapshot["document_checksum"] = "changed"
    service._artifacts.load_run_binding = AsyncMock(return_value=snapshot)
    service._artifacts.has_isolated_run_stage = AsyncMock(return_value=has_suggestion)
    service._queries.get_result = AsyncMock(
        return_value=None
        if change == "missing"
        else SimpleNamespace(document_id="document", payload={"final": True})
    )

    async def load_stage(tenant, document, run, name):
        assert name in {"baseline", "suggestion"}
        return deepcopy(stage)

    service._artifacts.load_isolated_run_stage.side_effect = load_stage
    gold = {
        "document_checksum": "e" * 64,
        "gold_checksum": "f" * 64,
        "versions": {"schema_version": "4.0.0"},
        "fields": {k: {"value": v} for k, v in values.items()},
    }
    validator = SimpleNamespace(
        validate=lambda value: SimpleNamespace(
            field_decisions=(
                SimpleNamespace(
                    field_path="is_seal",
                    route=SimpleNamespace(
                        value="review_required"
                        if change == "review" and value is final
                        else "accepted"
                    ),
                ),
            )
        )
    )
    args = dict(
        run_id="run",
        gold_document_id="gold",
        targets=("is_seal",),
        kind="catalog",
        expected_semantic_index_version="other" if change == "index_binding" else "semantic",
        gold_service=SimpleNamespace(frozen_detail=AsyncMock(return_value=gold)),
        validator=validator,
        codec=SimpleNamespace(load=lambda payload, _: final if payload.get("final") else result),
    )
    if change != "none":
        with pytest.raises(ResourceConflictError):
            await service.issue(context, **args)
        service._artifacts.store_pattern_acceptance.assert_not_awaited()
        return
    reference = await service.issue(context, **args)
    record = service._artifacts.store_pattern_acceptance.await_args.args[2]
    assert record["version"] == CATALOG_POLICY_VERSION
    assert set(record["evidence_checksums"]) == (
        {"baseline", "suggestion", "final"} if has_suggestion else {"baseline", "final"}
    )
    service._artifacts.load_pattern_acceptance.return_value = record
    await service.require_record("tenant", reference, "catalog")
    service._queries.get_result.return_value.payload = {"final": "changed"}
    with pytest.raises(ResourceConflictError, match="evidence changed"):
        await service.require_record("tenant", reference, "catalog")
    with pytest.raises(ResourceConflictError, match="acceptance required"):
        await service.require_record("tenant", reference, "memory")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tenant", "runtime", "semantic", "pattern", "manifest"])
async def test_fixed_publication_rejects_binding_drift(change):
    service, pins = fixture()
    if change == "tenant":
        pins["tenant_id"] = "other"
    elif change == "runtime":
        pins["runtime_versions"] = {"schema_version": "old"}
    elif change == "semantic":
        service._semantics.verified_index_digest.return_value = "changed"
    elif change == "pattern":
        service._artifacts.load_pattern_index_manifest.return_value = None
    else:
        service._manifests.require_ready.return_value = None
    with pytest.raises(ResourceConflictError):
        await service.verify_pins("tenant", pins)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoked", "missing", "structure"])
async def test_source_approval_and_current_qualification_required(change):
    service, pins = fixture()
    if change == "revoked":
        service._admissions.get.return_value.status.value = "suspended"
    elif change == "missing":
        service._examples.get_eligible_by_ids.return_value = ()
    else:
        service._source.resolve_pattern.return_value = None
    with pytest.raises(ResourceConflictError):
        await service.source_facts("tenant", pins, ("example",))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["success", "ranking_only", "wrong", "review", "no_application", "cross_gold", "old_schema"],
)
async def test_issue_uses_stored_evidence_and_frozen_gold(change):
    service, pins = fixture()
    context = TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission))
    values = {field: None for field in InvoiceExtraction.model_fields}
    values["is_seal"] = "DN"
    invoice = InvoiceExtraction.model_validate(values)
    match = SimpleNamespace(
        field_path="is_seal",
        applied_to_scoring=True,
        relation="equivalent",
        supporting_example_ids=("example",),
    )
    match.applied_to_ranking = change == "ranking_only"
    match.applied_to_scoring = change != "ranking_only"
    link = SimpleNamespace(pattern_matches=() if change == "no_application" else (match,))
    result = ExtractionResult(invoice, (), (), field_binding_evidence=(link,))
    stage = {"binding": pins, "run_id": "run", "document_id": "document", "extraction": {}}
    service._artifacts.load_isolated_run_stage.return_value = deepcopy(stage)
    gold = {
        "document_checksum": "e" * 64,
        "gold_checksum": "f" * 64,
        "versions": {"schema_version": "other" if change == "old_schema" else "4.0.0"},
        "fields": {k: {"value": v} for k, v in values.items()},
    }
    if change == "wrong":
        gold["fields"]["is_seal"]["value"] = "CN"
    if change == "cross_gold":
        gold["document_checksum"] = "other"
    validator = SimpleNamespace(
        validate=lambda _: SimpleNamespace(
            field_decisions=(
                SimpleNamespace(
                    field_path="is_seal",
                    route=SimpleNamespace(
                        value="review_required" if change == "review" else "accepted"
                    ),
                ),
            )
        )
    )
    args = dict(
        run_id="run",
        gold_document_id="gold",
        targets=("is_seal",),
        kind="memory",
        gold_service=SimpleNamespace(frozen_detail=AsyncMock(return_value=gold)),
        validator=validator,
        codec=SimpleNamespace(load=lambda *args: result),
    )
    if change in {"success", "ranking_only"}:
        assert await service.issue(context, **args) == {"object_id": "object", "checksum": "d" * 64}
        stored = service._artifacts.store_pattern_acceptance.await_args.args[2]
        assert stored["pattern_scoring_applications"] == (change == "success")
        assert stored["pattern_ranking_applications"] == (change == "ranking_only")
        assert stored["sources"][0]["admission_revision"] == 3
        service._artifacts.retain_publication_evidence.assert_awaited_once()
        retained = service._artifacts.retain_publication_evidence.await_args.args
        assert retained[0].tenant_id == context.tenant_id
        assert retained[0].recover_expired is False
        assert retained[1] == {"object_id": "object", "checksum": "d" * 64}
        assert retained[2] == context.actor_id
    else:
        with pytest.raises(ResourceConflictError):
            await service.issue(context, **args)
        service._artifacts.store_pattern_acceptance.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [None, {"version": "old-benefit-report", "passed": True}])
async def test_old_report_cannot_authorize_publication(record):
    service, _ = fixture()
    service._artifacts.load_pattern_acceptance.return_value = record
    with pytest.raises(ResourceConflictError, match="acceptance required"):
        await service.require_record(
            "tenant", {"object_id": "object", "checksum": "a" * 64}, "catalog"
        )


@pytest.mark.asyncio
async def test_catalog_publication_does_not_require_case_projection():
    service, pins = fixture()
    service._manifests.require_ready.side_effect = AssertionError("case gate must remain separate")
    await service.verify_pins("tenant", pins, kind="catalog")
    service._manifests.require_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_describe_record_checks_metadata_but_cannot_authorize_sources():
    service, pins = fixture()
    payload = {
        "version": POLICY_VERSION,
        "kind": "memory",
        "tenant_id": "tenant",
        "binding": pins,
        "run_id": "run",
        "document_id": "document",
        "document_checksum": "d" * 64,
        "gold_document_id": "gold",
        "gold_checksum": "g" * 64,
        "targets": ["is_seal"],
        "sources": [],
        "evidence_checksums": {"baseline": "a", "memory": "b", "suggestion": "c"},
        "passed": True,
        "incorrect_auto_passes": 0,
        "actual_mode": "apply",
        "pattern_scoring_applications": 1,
        "pattern_ranking_applications": 0,
    }
    service._artifacts.load_pattern_acceptance.return_value = payload
    service.source_facts = AsyncMock(side_effect=AssertionError("no scan"))
    reference = {"object_id": "object", "checksum": "a" * 64}
    assert await service.describe_record("tenant", reference, "memory") == payload
    service.source_facts.assert_not_awaited()
    service._semantics.verified_index_digest.assert_not_awaited()
    service._queries.get_run.assert_not_awaited()
    for key, value in (("tenant_id", "other"), ("passed", False), ("incorrect_auto_passes", 1)):
        invalid = {**payload, key: value}
        service._artifacts.load_pattern_acceptance.return_value = invalid
        with pytest.raises(ResourceConflictError):
            await service.describe_record("tenant", reference, "memory")


@pytest.mark.asyncio
async def test_catalog_activation_requires_new_record_and_never_old_benefit_report():
    from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
    from invoice_intelligence.domain.examples import IndexVersion

    governance = object.__new__(MemoryGovernanceService)
    context = TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission))
    index = SimpleNamespace(catalog_version=SimpleNamespace(value="catalog"))
    governance._field_semantic_projection = SimpleNamespace(
        get_index_version=AsyncMock(return_value=index),
        activate_index_version=AsyncMock(),
    )
    governance._field_alias_learning = SimpleNamespace(
        get_catalog_merge=AsyncMock(return_value=SimpleNamespace(status="ready"))
    )
    governance._accuracy_publication = SimpleNamespace(require_record=AsyncMock())
    governance._require_alias_holdout_evidence = AsyncMock(side_effect=AssertionError())
    with pytest.raises(ResourceConflictError, match="accuracy acceptance"):
        await governance.activate_field_semantic_index(
            context, "semantics", evaluation_run_id="old"
        )
    reference = {"object_id": "object", "checksum": "a" * 64}
    await governance.activate_field_semantic_index(
        context,
        "semantics",
        acceptance_reference=reference,
        reason="发布",
        idempotency_key="key",
    )
    governance._accuracy_publication.require_record.assert_awaited_once_with(
        "tenant", reference, "catalog", index_version="semantics"
    )
    governance._field_semantic_projection.activate_index_version.assert_awaited_once_with(
        "tenant",
        IndexVersion("semantics"),
        catalog_actor="actor",
        reason="发布",
        idempotency_key="key",
    )
    governance._require_alias_holdout_evidence.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_single_approved_catalog_can_publish_only_with_governance(valid):
    from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
    from invoice_intelligence.domain.examples import IndexVersion

    governance = object.__new__(MemoryGovernanceService)
    context = TrustedTenantContext("tenant", "actor", frozenset(MemoryPermission))
    index = SimpleNamespace(catalog_version=SimpleNamespace(value="catalog"))
    governance._field_semantic_projection = SimpleNamespace(
        get_index_version=AsyncMock(return_value=index),
        activate_index_version=AsyncMock(),
    )
    governance._field_alias_learning = SimpleNamespace(
        get_catalog_merge=AsyncMock(return_value=None),
        list_catalog_versions=AsyncMock(
            return_value=(
                SimpleNamespace(
                    catalog_version="catalog",
                    is_valid=valid,
                    approved_alias_count=1,
                ),
            )
        ),
    )
    governance._field_semantics = SimpleNamespace(list_definitions=AsyncMock(return_value=()))
    governance._accuracy_publication = SimpleNamespace(require_record=AsyncMock())
    reference = {"object_id": "object", "checksum": "a" * 64}
    if not valid:
        with pytest.raises(ResourceConflictError, match="approved governance"):
            await governance.activate_field_semantic_index(
                context,
                "semantics",
                acceptance_reference=reference,
                reason="发布",
                idempotency_key="key",
            )
        governance._field_semantic_projection.activate_index_version.assert_not_awaited()
        return
    await governance.activate_field_semantic_index(
        context,
        "semantics",
        acceptance_reference=reference,
        reason="发布",
        idempotency_key="key",
    )
    governance._field_semantic_projection.activate_index_version.assert_awaited_once_with(
        "tenant",
        IndexVersion("semantics"),
        catalog_actor="actor",
        reason="发布",
        idempotency_key="key",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "evidence", "source", "active", "expired"])
async def test_memory_record_readback_rechecks_evidence_sources_and_active_versions(change):
    import json
    from hashlib import sha256

    service, pins = fixture()
    evidence = {"run_id": "run", "binding": pins}
    checksum = sha256(
        json.dumps(
            evidence,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    facts = await service.source_facts("tenant", pins, ("example",))
    record = {
        "version": POLICY_VERSION,
        "kind": "memory",
        "tenant_id": "tenant",
        "binding": pins,
        "run_id": "run",
        "document_id": "document",
        "document_checksum": "e" * 64,
        "gold_document_id": "gold",
        "gold_checksum": "f" * 64,
        "targets": ["is_seal"],
        "sources": facts,
        "evidence_checksums": {stage: checksum for stage in ("baseline", "memory", "suggestion")},
        "passed": True,
        "incorrect_auto_passes": 0,
        "actual_mode": "shadow",
        "pattern_scoring_applications": 0,
        "pattern_ranking_applications": 1,
    }
    service._artifacts.load_pattern_acceptance.return_value = record
    service._artifacts.load_isolated_run_stage.return_value = evidence
    service._semantics.get_active_index_version = AsyncMock(
        return_value=SimpleNamespace(
            index_version=SimpleNamespace(value="semantic"),
        )
    )
    service._examples.get_active_version = AsyncMock(return_value=SimpleNamespace(value="patterns"))
    if change == "evidence":
        service._artifacts.load_isolated_run_stage.return_value = {"changed": True}
    elif change == "source":
        service._admissions.get.return_value.revision += 1
    elif change == "active":
        service._examples.get_active_version.return_value.value = "other"
    elif change == "expired":
        service._artifacts.load_pattern_acceptance.return_value = None
    reference = {"object_id": "object", "checksum": "a" * 64}
    if change == "none":
        loaded = await service.require_record("tenant", reference, "memory", require_active=True)
        assert loaded == record
    else:
        with pytest.raises(ResourceConflictError):
            await service.require_record("tenant", reference, "memory", require_active=True)
