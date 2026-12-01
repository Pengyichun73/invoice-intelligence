"""复用保存证据重评分，独立于原Run与准入决定。"""

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict, fields, is_dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from invoice_intelligence.application.errors import ResourceConflictError, ServiceUnavailableError
from invoice_intelligence.application.services.execution_optimization import (
    optimization_enabled,
    reuse_evidence,
    verify_in_batch,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    isolated_binding_scope,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldLabelMatchingBudget,
    FieldSemanticBindingRequest,
)
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    ocr_binding_evidence_id,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    SOURCE_POLICY_VERSION,
    trace_source_conflicts,
)
from invoice_intelligence.application.services.source_evidence_resolution import (
    source_snapshot_checksum as source_checksum,
)
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import IndexVersion, ReviewedExample
from invoice_intelligence.domain.extraction import OCRProviderStatus, RawOCRResult
from invoice_intelligence.domain.field_semantics import FieldSemanticCatalogVersion
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.domain.temporal import parse_current_datetime


def _technical_digest(value: Any) -> str:
    def canonical(item: Any) -> Any:
        if is_dataclass(item):
            return canonical(asdict(item))
        if isinstance(item, Enum):
            return canonical(item.value)
        if isinstance(item, dict):
            return {key: canonical(val) for key, val in item.items()}
        if isinstance(item, (set, frozenset)):
            return sorted((canonical(val) for val in item), key=source_checksum)
        if isinstance(item, (list, tuple)):
            return [canonical(val) for val in item]
        return item

    return source_checksum(canonical(value if is_dataclass(value) else vars(value)))


def _technical_content(value: Any) -> Any:
    """只复制确定性内容，不重复执行asdict的递归深拷贝。"""
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _technical_content(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Enum):
        return _technical_content(value.value)
    if isinstance(value, dict):
        return {key: _technical_content(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_technical_content(item) for item in value), key=source_checksum)
    if isinstance(value, (list, tuple)):
        return [_technical_content(item) for item in value]
    if type(value) not in {str, bool, int, float, type(None), datetime, Decimal}:
        raise TypeError("Unsupported technical snapshot value")
    return value


def _content_key(value: Any) -> object:
    if isinstance(value, dict):
        return (dict, tuple((_content_key(key), _content_key(item)) for key, item in value.items()))
    if isinstance(value, list):
        return (list, tuple(_content_key(item) for item in value))
    if type(value) not in {str, bool, int, float, type(None), datetime, Decimal}:
        raise TypeError("Unsupported technical snapshot key")
    # bool/int、负零、Decimal表示及不同时区表示不能因Python相等规则发生碰撞。
    return (type(value), value.hex() if type(value) is float else str(value))


class SourceRevalidationService:
    """组合既有评分服务；对象只用于来源资格，不覆盖业务结果。"""

    def __init__(
        self,
        queries: Any,
        documents: Any,
        admissions: Any,
        artifacts: Any,
        catalog: Any,
        projections: Any,
        binding: Any,
        comparison: Any,
        codec: Any,
        schema: type,
        *,
        local_providers: bool,
        final_gate: Callable[[dict[str, Any], str], bool] | None = None,
        preview_verifier: Callable[..., Awaitable[str | None]] | None = None,
    ) -> None:
        self._queries, self._documents, self._admissions = queries, documents, admissions
        self._artifacts, self._catalog, self._projections = artifacts, catalog, projections
        self._binding, self._comparison, self._codec, self._schema = (
            binding,
            comparison,
            codec,
            schema,
        )
        self._local_providers = local_providers
        self._final_gate = final_gate
        self._preview_verifier = preview_verifier
        self._preview_results: dict[str, dict[str, Any]] = {}

    async def _scope_checksums(
        self, tenant_id: str, definitions: Any, index: Any, publication: dict[str, str] | None
    ) -> dict[str, str]:
        def original() -> dict[str, str]:
            return dict(
                catalog_checksum=source_checksum([_technical_digest(d) for d in definitions]),
                semantic_index_checksum=(
                    publication["semantic_checksum"]
                    if publication is not None
                    else _technical_digest(index)
                ),
                binding_policy_checksum=_technical_digest(self._binding._policy),
                comparison_policy_checksum=_technical_digest(self._comparison._policy),
            )

        if not optimization_enabled(tenant_id):
            return original()

        def technical(value: Any) -> Any:
            return _technical_content(value if is_dataclass(value) else vars(value))

        try:
            content = dict(
                catalog=[technical(item) for item in definitions],
                index=(technical(index) if publication is None else None),
                binding=technical(self._binding._policy),
                comparison=technical(self._comparison._policy),
                publication_checksum=(
                    publication["semantic_checksum"] if publication is not None else None
                ),
            )
            key = ("source-revalidation-technical-v1", tenant_id, _content_key(content))
        except TypeError:
            return original()

        async def calculate() -> dict[str, str]:
            return dict(
                catalog_checksum=source_checksum([source_checksum(d) for d in content["catalog"]]),
                semantic_index_checksum=(
                    content["publication_checksum"]
                    if publication is not None
                    else source_checksum(content["index"])
                ),
                binding_policy_checksum=source_checksum(content["binding"]),
                comparison_policy_checksum=source_checksum(content["comparison"]),
            )

        return await reuse_evidence(tenant_id, key, calculate)

    async def _scope(
        self,
        example: ReviewedExample,
        publication: dict[str, str] | None = None,
        *,
        pre_admission: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        admission, result, run, document = await asyncio.gather(
            self._admissions.get(example.tenant_id, example.example_id),
            self._queries.get_result(example.run_id, example.tenant_id),
            self._queries.get_run(example.run_id, example.tenant_id),
            self._documents.get_document(example.document_id, example.tenant_id),
        )
        allowed = (
            {MemoryAdmissionStatus.PENDING, MemoryAdmissionStatus.QUARANTINED}
            if pre_admission
            else {MemoryAdmissionStatus.APPROVED}
        )
        if (
            admission is None
            or admission.status not in allowed
            or not example.is_reviewed
            or not example.is_valid
            or example.reviewed_value is None
        ):
            raise ResourceConflictError(
                "Source revalidation requires an approved non-empty example"
            )
        if (
            result is None
            or run is None
            or run.status.value != "completed"
            or result.document_id != example.document_id
            or run.identity.document_id != example.document_id
            or document is None
            or document.storage_status != "available"
        ):
            raise ResourceConflictError("Source revalidation saved result unavailable")
        expiry = getattr(document, "retention_until", None)
        if expiry is not None and (
            expiry.replace(tzinfo=UTC) if expiry.tzinfo is None else expiry
        ) <= datetime.now(UTC):
            raise ResourceConflictError("Source revalidation saved result unavailable")
        if publication is not None:
            if (
                set(publication)
                != {
                    "tenant_id",
                    "schema_version",
                    "catalog_version",
                    "semantic_index_version",
                    "semantic_checksum",
                }
                or publication["tenant_id"] != example.tenant_id
                or publication["schema_version"] != example.schema_version
                or self._preview_verifier is None
            ):
                raise ResourceConflictError("Source publication replay binding invalid")

            async def verify_projection() -> str | None:
                return await self._preview_verifier(
                    example.tenant_id,
                    IndexVersion(publication["semantic_index_version"]),
                    catalog_version=publication["catalog_version"],
                    schema_version=example.schema_version,
                )

            digest = await verify_in_batch(
                example.tenant_id,
                (
                    "source_semantic_projection",
                    example.tenant_id,
                    example.schema_version,
                    publication["semantic_index_version"],
                    publication["catalog_version"],
                    publication["semantic_checksum"],
                ),
                verify_projection,
            )
            if not digest or digest != publication["semantic_checksum"]:
                raise ResourceConflictError("Source publication replay index changed")
        definitions = await self._catalog.list_definitions(
            example.tenant_id,
            document_type=example.document_type,
            **(
                {"catalog_version": FieldSemanticCatalogVersion(publication["catalog_version"])}
                if publication is not None
                else {}
            ),
        )
        versions = {d.catalog_version.value for d in definitions if d.is_valid}
        if len(versions) != 1 or len(definitions) != 18:
            raise ResourceConflictError("Source revalidation catalog incomplete")
        index = (
            await self._projections.get_version(
                example.tenant_id, IndexVersion(publication["semantic_index_version"])
            )
            if publication is not None
            else await self._projections.get_active_version(
                example.tenant_id, example.schema_version
            )
        )
        version = next(iter(versions))
        if index is None and publication is None:
            raise ResourceConflictError("Source revalidation active semantic index unavailable")
        if (
            index is None
            or not index.ready_for_activation
            or index.catalog_version.value != version
        ):
            raise ResourceConflictError("Source revalidation catalog and semantic index differ")
        checksums = await self._scope_checksums(example.tenant_id, definitions, index, publication)
        scope = dict(
            version="source-revalidation-v3",
            source_policy_version=SOURCE_POLICY_VERSION,
            tenant_id=example.tenant_id,
            example_id=example.example_id,
            run_id=example.run_id,
            document_id=example.document_id,
            document_checksum=document.checksum,
            admission_revision=admission.revision,
            example_fingerprint=example.fingerprint,
            schema_version=example.schema_version,
            catalog_version=version,
            semantic_index_version=index.index_version.value,
            binding_policy=self._binding._policy.version,
            comparison_policy=self._comparison._policy.version,
            **checksums,
            source_checksum=source_checksum(result.payload),
        )
        if pre_admission:
            scope.update(
                purpose="admission_source_precheck", admission_status=admission.status.value
            )
        if publication is not None:
            scope.update(
                version="source-publication-replay-v1",
                purpose="publication_preflight",
                semantic_checksum=publication["semantic_checksum"],
                semantic_index_checksum=publication["semantic_checksum"],
            )
        if not result.payload.get("raw_ocr_observations"):
            observations, references = await self._artifacts.load_saved_ocr(
                example.tenant_id,
                example.document_id,
                created_before=example.created_at,
            )
            if not observations or not references:
                raise ResourceConflictError("Source revalidation saved OCR missing")
            scope["saved_ocr_checksum"] = source_checksum(
                {"references": references, "observations": [asdict(o) for o in observations]}
            )
        return scope, result.payload

    async def load(self, example: ReviewedExample) -> dict[str, Any] | None:
        if self._binding is None or self._comparison is None:
            return None
        from invoice_intelligence.application.services.extraction_binding_context import (
            current_isolated_binding,
        )

        binding = current_isolated_binding(example.tenant_id)
        if binding is not None and binding.get("semantic_checksum"):
            keys = ("tenant_id", "catalog_version", "semantic_index_version", "semantic_checksum")
            publication = {key: binding[key] for key in keys}
            publication["schema_version"] = example.schema_version
            try:
                scope, original = await self._scope(example, publication)
                saved = await self._artifacts.load_source_revalidation(
                    example.tenant_id,
                    example.document_id,
                    source_checksum(scope),
                )
                if saved is not None:
                    if (
                        saved.get("scope") != scope
                        or not isinstance(saved.get("result"), dict)
                        or saved["result"].get("invoice") != original.get("invoice")
                    ):
                        raise ResourceConflictError("Publication source evidence damaged")
                    return saved
            except ResourceConflictError:
                return None
        try:
            scope, original = await self._scope(example)
        except ResourceConflictError:
            return None
        key = source_checksum(scope)
        saved = await self._artifacts.load_source_revalidation(
            example.tenant_id, example.document_id, key
        )
        if saved is None:
            return None
        if saved.get("scope") != scope or not isinstance(saved.get("result"), dict):
            raise ResourceConflictError("Source revalidation evidence damaged")
        if saved["result"].get("invoice") != original.get("invoice"):
            raise ResourceConflictError("Source revalidation cannot change current values")
        return saved

    async def revalidate(
        self,
        context: TrustedTenantContext,
        example: ReviewedExample,
        *,
        expected_revision: int,
        source_snapshot_checksum: str,
        document_checksum: str,
    ) -> dict[str, Any]:
        admission = await self._admissions.get(example.tenant_id, example.example_id)
        return await self._execute(
            context,
            example,
            expected_revision=expected_revision,
            source_snapshot_checksum=source_snapshot_checksum,
            document_checksum=document_checksum,
            pre_admission=admission is not None
            and admission.status
            in {MemoryAdmissionStatus.PENDING, MemoryAdmissionStatus.QUARANTINED},
        )

    async def load_precheck(self, example: ReviewedExample) -> dict[str, Any] | None:
        """准入前记录仅供详情和人工复核，不进入正式来源解析。"""
        try:
            scope, original = await self._scope(example, pre_admission=True)
        except ResourceConflictError:
            return None
        saved = await self._artifacts.load_source_revalidation(
            example.tenant_id, example.document_id, source_checksum(scope)
        )
        if saved is not None and (
            saved.get("scope") != scope
            or not isinstance(saved.get("result"), dict)
            or saved["result"].get("invoice") != original.get("invoice")
        ):
            raise ResourceConflictError("Source precheck evidence damaged")
        return saved

    async def preview_publication(
        self, context: TrustedTenantContext, example: ReviewedExample, publication: dict[str, str]
    ) -> dict[str, Any]:
        """仅由受控发布服务调用；预检对象不进入正式load路径。"""
        scope, original = await self._scope(example, publication)
        return await self._execute(
            context,
            example,
            expected_revision=scope["admission_revision"],
            source_snapshot_checksum=source_checksum(original.get("field_binding_evidence", [])),
            document_checksum=scope["document_checksum"],
            publication=publication,
        )

    async def _execute(
        self,
        context: TrustedTenantContext,
        example: ReviewedExample,
        *,
        expected_revision: int,
        source_snapshot_checksum: str,
        document_checksum: str,
        publication: dict[str, str] | None = None,
        pre_admission: bool = False,
    ) -> dict[str, Any]:
        if context.tenant_id != example.tenant_id:
            raise ResourceConflictError("Source revalidation tenant differs")
        if not self._local_providers or self._binding is None or self._comparison is None:
            raise ServiceUnavailableError("Source revalidation requires local semantic providers")
        scope, payload = await self._scope(example, publication, pre_admission=pre_admission)
        if (
            scope["admission_revision"] != expected_revision
            or scope["document_checksum"] != document_checksum
            or source_checksum(payload.get("field_binding_evidence", []))
            != source_snapshot_checksum
        ):
            raise ResourceConflictError("Source evidence snapshot changed")
        document = await self._documents.get_document(example.document_id, example.tenant_id)
        if not await self._artifacts.verify_original_content(
            document.storage_uri, document.checksum
        ):
            raise ResourceConflictError("Source revalidation original checksum changed")
        key = source_checksum(scope)
        existing = (
            await self._artifacts.load_source_revalidation(
                example.tenant_id, example.document_id, key
            )
            if publication is not None or pre_admission
            else await self.load(example)
        )
        if existing is not None:
            if (
                existing.get("scope") != scope
                or not isinstance(existing.get("result"), dict)
                or existing["result"].get("invoice") != payload.get("invoice")
            ):
                raise ResourceConflictError("Source revalidation evidence damaged")
            return existing
        replay_key = source_checksum(
            {
                k: v
                for k, v in scope.items()
                if k not in {"example_id", "example_fingerprint", "admission_revision"}
            }
        )
        if replay_key in self._preview_results:
            result = deepcopy(self._preview_results[replay_key])
        else:
            result = await self._recompute(example, payload, scope)
            if len(self._preview_results) >= 32:
                self._preview_results.pop(next(iter(self._preview_results)))
            self._preview_results[replay_key] = deepcopy(result)
        latest, _ = await self._scope(example, publication, pre_admission=pre_admission)
        if latest != scope:
            raise ResourceConflictError("Source evidence snapshot changed")
        if result.get("invoice") != payload.get("invoice"):
            original_invoice, current_invoice = payload.get("invoice"), result.get("invoice")
            if (
                not isinstance(original_invoice, dict)
                or not isinstance(current_invoice, dict)
                or set(original_invoice) != set(current_invoice)
                or any(
                    value != current_invoice[field]
                    and not (
                        field in {"invoice_date", "bookkeeping_datetime"}
                        and isinstance(value, str)
                        and isinstance(current_invoice[field], str)
                        and parse_current_datetime(value) is not None
                        and parse_current_datetime(value)
                        == parse_current_datetime(current_invoice[field])
                    )
                    for field, value in original_invoice.items()
                )
            ):
                raise ResourceConflictError("Source revalidation cannot change current values")
            # 日期类型的只读年月日视图不得改写保存的历史值表示。
            result["invoice"] = deepcopy(original_invoice)
        gate_passed = self._final_gate is not None and self._final_gate(result, example.field_path)
        evidence = dict(
            scope=scope,
            result=result,
            actor_id=context.actor_id,
            final_field_gate=dict(field_path=example.field_path, passed=gate_passed),
        )
        await self._artifacts.store_source_revalidation(
            example.tenant_id, example.document_id, key, evidence
        )
        saved = (
            await self._artifacts.load_source_revalidation(
                example.tenant_id, example.document_id, key
            )
            if publication is not None or pre_admission
            else await self.load(example)
        )
        if saved is None:
            raise ResourceConflictError("Source evidence snapshot changed")
        return saved

    async def _recompute(
        self, example: ReviewedExample, payload: dict[str, Any], scope: dict[str, Any]
    ) -> dict[str, Any]:
        baseline = self._codec.load(payload, self._schema)
        if not baseline.raw_ocr_observations:
            observations, references = await self._artifacts.load_saved_ocr(
                example.tenant_id,
                example.document_id,
                created_before=example.created_at,
            )
            if (
                not observations
                or not references
                or source_checksum(
                    {"references": references, "observations": [asdict(o) for o in observations]}
                )
                != scope.get("saved_ocr_checksum")
            ):
                raise ResourceConflictError("Source revalidation saved OCR missing")
            baseline = replace(baseline, raw_ocr_observations=observations)
        # 保留Vision及硬冲突，OCR派生关联由真实原始观察重新计算。
        raw_ids = {
            ocr_binding_evidence_id(example.document_id, observation)
            for observation in baseline.raw_ocr_observations
        }
        visual = [
            link
            for link in baseline.field_binding_evidence
            if not (link.current_value_source or "").startswith("ocr:")
            and link.evidence_id not in raw_ids
        ]
        budget = FieldLabelMatchingBudget(0)
        with isolated_binding_scope(scope):
            rebound = []
            for link in visual:
                decision = await self._binding.bind(
                    FieldSemanticBindingRequest(
                        example.tenant_id,
                        example.document_type,
                        example.schema_version,
                        link,
                        budget,
                    )
                )
                rebound.append(
                    replace(
                        link,
                        binding_decision=decision.to_summary(),
                        candidate_field_paths=tuple(
                            c.canonical_field_path for c in decision.candidates
                        ),
                    )
                )
            replay = await self._comparison.compare(
                tenant_id=example.tenant_id,
                document_id=example.document_id,
                document_type=example.document_type,
                result=replace(
                    baseline, field_binding_evidence=tuple(rebound), ocr_observations=()
                ),
                raw_results=(
                    RawOCRResult(OCRProviderStatus.AVAILABLE, baseline.raw_ocr_observations),
                ),
                label_matching_budget=budget,
            )
        result = self._codec.dump(replay)
        # 旧冲突逐项追踪；无法恢复依据时保留，不由新评分直接清除。
        hard = [
            c
            for c in payload.get("ocr_comparisons", [])
            if c.get("outcome") == "conflicting" or c.get("conflicting_sources")
        ]
        traces = {}
        retained = []
        for comparison in hard:
            path = comparison.get("canonical_field_path")
            reasons, trace = trace_source_conflicts(payload, result, path)
            traces[path] = trace
            if reasons:
                retained.append(comparison)
        result["source_conflict_diagnostics"] = traces
        hard = retained
        if hard:
            paths = {c.get("canonical_field_path") for c in hard}
            result["ocr_comparisons"] = [
                c
                for c in result.get("ocr_comparisons", [])
                if c.get("canonical_field_path") not in paths
            ] + hard
        return result
