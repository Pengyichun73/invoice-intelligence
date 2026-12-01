"""Multi-category hybrid retrieval for human-reviewed invoice examples."""

import asyncio
import json
import logging
import math
import time
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal, cast
from uuid import uuid4

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.ports.admission import MemoryAdmissionRepository
from invoice_intelligence.application.ports.examples import (
    DenseEmbeddingProvider,
    ExampleIndexStore,
    ExampleRedactor,
    HybridSearchOptions,
    IndexProjectionRepository,
    QueryRewriteProvider,
    RerankingProvider,
    SparseEmbeddingProvider,
)
from invoice_intelligence.application.ports.field_patterns import FieldPatternSource
from invoice_intelligence.application.ports.governance import (
    RetrievalTelemetryContext,
    RetrievalTelemetryRepository,
)
from invoice_intelligence.application.ports.memory import CorrectionScopeResolver
from invoice_intelligence.application.services.evaluation_provider_failure import (
    cached_evaluation_value,
    remember_evaluation_value,
    should_abort_evaluation,
)
from invoice_intelligence.application.services.execution_optimization import (
    optimization_enabled,
    reuse_evidence,
    verification_batch,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    current_isolated_binding,
)
from invoice_intelligence.application.services.field_patterns import pattern_from_index_text
from invoice_intelligence.application.services.field_semantic_catalog import (
    FieldSemanticCatalog,
)
from invoice_intelligence.application.services.pattern_index_manifest import (
    PatternIndexManifestService,
)
from invoice_intelligence.domain.examples import (
    ExampleLabelType,
    ExampleProjectionContract,
    ExampleScope,
    IndexVersion,
    ModelVersion,
    PromptVersion,
    RetrievalContext,
    RetrievalPolicyVersion,
    RetrievalRecallSource,
    RetrievalScore,
    RetrievedExample,
    ReviewedExamplePromptContext,
    ReviewedExamplePromptReference,
    SparseVector,
)
from invoice_intelligence.domain.extraction import EvidenceSource, FieldEvidence, Readability
from invoice_intelligence.domain.field_patterns import extract_value_shape, shape_similarity
from invoice_intelligence.domain.field_semantics import (
    FieldBindingEvidence,
    FieldSemanticCatalogVersion,
    FieldSemanticPromptCatalog,
    compact_field_label,
)
from invoice_intelligence.domain.governance import (
    IndexGovernanceRecord,
    RetrievalStageMetrics,
    RetrievalTrace,
)

logger = logging.getLogger(__name__)

_RETRIEVAL_LABELS = (
    ExampleLabelType.CONFIRMED_CORRECT,
    ExampleLabelType.CORRECTED,
    ExampleLabelType.CONFIRMED_INCORRECT,
)
_RECALL_SOURCE_ORDER = (
    RetrievalRecallSource.DENSE,
    RetrievalRecallSource.SPARSE,
    RetrievalRecallSource.HYBRID,
)


@dataclass(frozen=True, slots=True)
class HybridRetrievalInput:
    """Current field observations used only to retrieve scoped historical priors."""

    tenant_id: str
    document_type: str
    field_path: str
    schema_version: str
    catalog_version: str
    field_evidence: FieldEvidence
    vendor_fingerprint: str | None = None
    template_fingerprint: str | None = None
    not_before: datetime | None = None
    excluded_document_ids: tuple[str, ...] = ()
    excluded_checksums: tuple[str, ...] = ()
    semantic_query: str | None = None
    index_version: IndexVersion | None = None
    current_run_id: str | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("tenant_id", self.tenant_id),
            ("document_type", self.document_type),
            ("field_path", self.field_path),
            ("schema_version", self.schema_version),
            ("catalog_version", self.catalog_version),
        ):
            if not value.strip() or value != value.strip():
                raise ValueError(f"{name} must be non-empty and normalized")
        if self.field_evidence.field_path != self.field_path:
            raise ValueError("field_evidence must match the requested field_path")
        for name, optional_value in (
            ("vendor_fingerprint", self.vendor_fingerprint),
            ("template_fingerprint", self.template_fingerprint),
        ):
            if optional_value is not None and (
                not optional_value.strip() or optional_value != optional_value.strip()
            ):
                raise ValueError(f"{name} must be non-empty and normalized when supplied")
        if self.not_before is not None and (
            self.not_before.tzinfo is None or self.not_before.utcoffset() is None
        ):
            raise ValueError("not_before must be timezone-aware when supplied")

    @property
    def scope(self) -> ExampleScope:
        return ExampleScope(
            tenant_id=self.tenant_id,
            document_type=self.document_type,
            field_path=self.field_path,
            schema_version=self.schema_version,
            catalog_version=self.catalog_version,
        )


@dataclass(frozen=True, slots=True)
class CategoryRetrievalPolicy:
    """Bounded retrieval and rerank policy for one human-reviewed label."""

    candidate_k: int
    top_k: int
    min_relevance_score: float
    dense_weight: float
    sparse_weight: float

    def __post_init__(self) -> None:
        if self.candidate_k <= 0 or self.top_k <= 0:
            raise ValueError("Retrieval candidate_k and top_k must be greater than zero")
        if self.top_k > self.candidate_k:
            raise ValueError("Retrieval top_k must not exceed candidate_k")
        values = (
            self.min_relevance_score,
            self.dense_weight,
            self.sparse_weight,
        )
        if any(not math.isfinite(value) for value in values):
            raise ValueError("Retrieval scores and weights must be finite")
        if self.dense_weight < 0 or self.sparse_weight < 0:
            raise ValueError("Retrieval weights must not be negative")
        if self.dense_weight + self.sparse_weight <= 0:
            raise ValueError("At least one retrieval weight must be greater than zero")


@dataclass(frozen=True, slots=True)
class HybridRetrievalPolicy:
    """Versioned defaults and exact field-path overrides for all label classes."""

    fusion_strategy: Literal["weighted", "rrf"]
    defaults: Mapping[ExampleLabelType, CategoryRetrievalPolicy]
    field_overrides: Mapping[
        str,
        Mapping[ExampleLabelType, CategoryRetrievalPolicy],
    ]
    version: RetrievalPolicyVersion

    def __post_init__(self) -> None:
        if self.fusion_strategy not in {"weighted", "rrf"}:
            raise ValueError("Unsupported retrieval fusion strategy")
        if set(self.defaults) != set(_RETRIEVAL_LABELS):
            raise ValueError("Retrieval defaults must configure all reviewed label classes")
        for field_path, overrides in self.field_overrides.items():
            if not field_path.strip() or field_path != field_path.strip():
                raise ValueError("Retrieval field override paths must be normalized")
            if not overrides:
                raise ValueError("Retrieval field overrides must not be empty")
            if any(label not in _RETRIEVAL_LABELS for label in overrides):
                raise ValueError("Retrieval field override contains an unsupported label")

    def for_field(
        self,
        field_path: str,
        label_type: ExampleLabelType,
    ) -> CategoryRetrievalPolicy:
        return self.field_overrides.get(field_path, {}).get(
            label_type,
            self.defaults[label_type],
        )


@dataclass(frozen=True, slots=True)
class _CategoryOutcome:
    results: tuple[RetrievedExample, ...]
    dense_candidate_count: int
    sparse_candidate_count: int
    rerank_candidate_count: int
    hybrid_search_ms: float
    rerank_ms: float


class HybridExampleRetrievalService:
    """Retrieve reviewed priors without choosing invoice values or workflow routes."""

    def __init__(
        self,
        *,
        projection_repository: IndexProjectionRepository,
        admission_repository: MemoryAdmissionRepository,
        index_store: ExampleIndexStore,
        redactor: ExampleRedactor,
        dense_embedding_provider: DenseEmbeddingProvider,
        sparse_embedding_provider: SparseEmbeddingProvider | None,
        reranking_provider: RerankingProvider,
        query_rewrite_provider: QueryRewriteProvider | None,
        policy: HybridRetrievalPolicy,
        dense_model_version: ModelVersion,
        sparse_model_version: ModelVersion | None,
        rerank_model_version: ModelVersion,
        prompt_version: PromptVersion,
        query_facts_resolver: CorrectionScopeResolver,
        field_semantic_catalog: FieldSemanticCatalog[Any],
        schema_version: str,
        feature_fingerprint_salt: str,
        max_fields: int,
        extraction_max_concurrent_fields: int = 3,
        retention_days: int | None = None,
        telemetry_repository: RetrievalTelemetryRepository | None = None,
        telemetry_context: RetrievalTelemetryContext | None = None,
        threshold_version: str | None = None,
        pattern_source: FieldPatternSource | None = None,
        index_manifests: PatternIndexManifestService | None = None,
        execution_optimization_enabled: bool = False,
    ) -> None:
        if not schema_version.strip():
            raise ValueError("Example retrieval Schema version must not be empty")
        if not feature_fingerprint_salt:
            raise ValueError("Example retrieval feature fingerprint salt is required")
        if max_fields <= 0:
            raise ValueError("Example retrieval max_fields must be greater than zero")
        if not 1 <= extraction_max_concurrent_fields <= 8:
            raise ValueError("Extraction retrieval concurrency must be between one and eight")
        if retention_days is not None and retention_days <= 0:
            raise ValueError("retention_days must be greater than zero when configured")
        self._projection_repository = projection_repository
        self._admissions = admission_repository
        self._index_store = index_store
        self._redactor = redactor
        self._dense_embeddings = dense_embedding_provider
        self._sparse_embeddings = sparse_embedding_provider
        self._reranker = reranking_provider
        self._query_rewriter = query_rewrite_provider
        self._policy = policy
        self._dense_model_version = dense_model_version
        self._sparse_model_version = sparse_model_version
        self._rerank_model_version = rerank_model_version
        self._prompt_version = prompt_version
        self._query_facts_resolver = query_facts_resolver
        self._field_semantic_catalog = field_semantic_catalog
        self._schema_version = schema_version
        self._feature_fingerprint_salt = feature_fingerprint_salt
        self._max_fields = max_fields
        self._extraction_max_concurrent_fields = extraction_max_concurrent_fields
        self._retention_days = retention_days
        self._telemetry_repository = telemetry_repository
        self._telemetry_context = telemetry_context
        self._threshold_version = threshold_version or policy.version.value
        self._pattern_source = pattern_source
        self._index_manifests = index_manifests
        self._execution_optimization_enabled = execution_optimization_enabled

    async def active_index_version(self, tenant_id: str) -> IndexVersion | None:
        """Read the active tenant index without producing retrieval telemetry."""

        return await self._projection_repository.get_active_version(tenant_id)

    async def active_index_governance(self, tenant_id: str) -> IndexGovernanceRecord | None:
        version = await self._projection_repository.get_active_version(tenant_id)
        if version is None:
            return None
        return await self._projection_repository.get_index_governance(tenant_id, version)

    async def index_governance(
        self,
        tenant_id: str,
        version: IndexVersion,
    ) -> IndexGovernanceRecord | None:
        return await self._projection_repository.get_index_governance(tenant_id, version)

    def evaluation_model_versions(self) -> dict[str, str]:
        """Return configured retrieval versions for resumable evaluation checkpoints."""
        return {
            "dense_model_version": self._dense_model_version.value,
            "sparse_model_version": (
                self._sparse_model_version.value if self._sparse_model_version else "none"
            ),
            "rerank_model_version": self._rerank_model_version.value,
            "retrieval_prompt_version": self._prompt_version.value,
            "retrieval_policy_version": self._policy.version.value,
        }

    async def verify_pattern_reference(
        self,
        tenant_id: str,
        reference: ReviewedExamplePromptReference,
    ) -> bool:
        """在模型调用前复核 PostgreSQL 准入和原运行关联。"""
        pattern = reference.field_pattern
        if pattern is None or self._pattern_source is None:
            return False
        manifests = getattr(self, "_index_manifests", None)
        if manifests is not None:
            await manifests.require_ready(
                tenant_id,
                reference.index_version,
                reference.schema_version,
                reference.document_type,
            )
        approved = await self._admissions.filter_approved_example_ids(
            tenant_id,
            (reference.example_id,),
        )
        if reference.example_id not in approved:
            return False
        scope = ExampleScope(
            tenant_id=tenant_id,
            document_type=reference.document_type,
            field_path=reference.field_path,
            schema_version=reference.schema_version,
            catalog_version=pattern.catalog_version,
        )
        examples = await self._projection_repository.get_many(scope, (reference.example_id,))
        if len(examples) != 1:
            return False
        example = examples[0]
        return bool(
            example.scope == scope
            and example.is_reviewed
            and example.is_valid
            and example.label_type == reference.label_type
            and await self._pattern_source.resolve_pattern(
                example,
                index_version=reference.index_version,
            )
            == pattern
        )

    async def verify_prior_pattern_reference(
        self,
        tenant_id: str,
        reference: ReviewedExamplePromptReference,
        current_run_id: str,
    ) -> bool:
        if not await self.verify_pattern_reference(tenant_id, reference):
            return False
        pattern = reference.field_pattern
        if pattern is None or self._pattern_source is None:
            return False
        admission = await self._admissions.get(tenant_id, reference.example_id)
        scope = ExampleScope(
            tenant_id,
            reference.document_type,
            reference.field_path,
            reference.schema_version,
            pattern.catalog_version,
        )
        examples = await self._projection_repository.get_many(scope, (reference.example_id,))
        return bool(
            admission is not None
            and admission.eligible_for_long_term_retrieval
            and len(examples) == 1
            and await self._pattern_source.precedes_run(
                examples[0],
                current_run_id,
                admission.updated_at,
            )
        )

    async def retrieve(
        self,
        request: HybridRetrievalInput,
        *,
        persist_telemetry: bool = True,
        fail_on_error: bool = False,
    ) -> RetrievalContext:
        """Return bounded positive examples and separately isolated hard negatives."""

        scope = request.scope
        trace_id = str(uuid4())
        created_at = datetime.now(UTC)
        started_at = time.perf_counter()
        index_version: IndexVersion | None = None
        stage = {
            "redaction_ms": 0.0,
            "index_lookup_ms": 0.0,
            "rewrite_ms": 0.0,
            "dense_embedding_ms": 0.0,
            "sparse_embedding_ms": 0.0,
            "hybrid_search_ms": 0.0,
            "rerank_ms": 0.0,
        }
        outcomes: dict[ExampleLabelType, _CategoryOutcome] = {}
        binding = (
            self._telemetry_context.bind(trace_id, scope.tenant_id)
            if self._telemetry_context is not None
            else nullcontext()
        )
        try:
            with binding:
                stage_started = time.perf_counter()
                redacted_query = self._redactor.redact_query(
                    scope,
                    request.field_evidence,
                    request.vendor_fingerprint,
                    request.template_fingerprint,
                )
                if request.semantic_query is not None:
                    redacted_query += "\nCURRENT_FIELD_PATTERN\n" + request.semantic_query
                stage["redaction_ms"] = self._elapsed_ms(stage_started)

                stage_started = time.perf_counter()
                index_version = request.index_version or (
                    await self._projection_repository.get_active_version(scope.tenant_id)
                )
                record = (
                    await self._projection_repository.get_index_governance(
                        scope.tenant_id,
                        index_version,
                    )
                    if index_version is not None
                    else None
                )
                stage["index_lookup_ms"] = self._elapsed_ms(stage_started)
                if (
                    index_version is None
                    or record is None
                    or not record.is_valid
                    or record.projection_contract is not ExampleProjectionContract.FIELD_PATTERN_V1
                ):
                    if request.index_version is not None:
                        raise ValueError("Pinned example index is unavailable")
                    context = self._empty_context(trace_id, scope, None)
                    if persist_telemetry:
                        await self._persist_trace(
                            context,
                            outcomes,
                            stage,
                            created_at,
                            started_at,
                            succeeded=True,
                            error_code=None,
                        )
                    self._clear_trace(trace_id)
                    return context

                manifests = getattr(self, "_index_manifests", None)
                if manifests is not None:
                    await manifests.require_ready(
                        scope.tenant_id,
                        index_version,
                        scope.schema_version,
                        scope.document_type,
                    )
                stage_started = time.perf_counter()
                query = (
                    redacted_query
                    if request.semantic_query is not None
                    else await self._rewrite_or_original(redacted_query, scope)
                )
                stage["rewrite_ms"] = self._elapsed_ms(stage_started)

                stage_started = time.perf_counter()
                dense_embedding = (
                    await self._optimized_dense(scope.tenant_id, query)
                    if self._optimization_enabled(scope.tenant_id)
                    else await self._embed_dense(query)
                )
                stage["dense_embedding_ms"] = self._elapsed_ms(stage_started)

                stage_started = time.perf_counter()
                sparse_embedding = await self._embed_sparse(query)
                stage["sparse_embedding_ms"] = self._elapsed_ms(stage_started)

                for label_type in _RETRIEVAL_LABELS:
                    outcome = await self._retrieve_category(
                        scope=scope,
                        query=query,
                        dense_embedding=dense_embedding,
                        sparse_embedding=sparse_embedding,
                        index_version=index_version,
                        label_type=label_type,
                        template_fingerprint=request.template_fingerprint,
                        not_before=request.not_before,
                        excluded_document_ids=request.excluded_document_ids,
                        excluded_checksums=request.excluded_checksums,
                        current_shape=extract_value_shape(
                            request.field_evidence.candidate_values[0]
                            if len(request.field_evidence.candidate_values) == 1
                            else None
                        ),
                        current_run_id=request.current_run_id,
                    )
                    outcomes[label_type] = outcome
                    stage["hybrid_search_ms"] += outcome.hybrid_search_ms
                    stage["rerank_ms"] += outcome.rerank_ms
        except Exception as exc:
            if fail_on_error or isinstance(exc, ResourceConflictError):
                self._clear_trace(trace_id)
                raise
            logger.warning(
                "Reviewed-example retrieval failed; continuing without historical context"
            )
            context = self._empty_context(trace_id, scope, index_version)
            if persist_telemetry:
                await self._persist_trace(
                    context,
                    outcomes,
                    stage,
                    created_at,
                    started_at,
                    succeeded=False,
                    error_code=self._safe_error_code(exc),
                )
            self._clear_trace(trace_id)
            return context

        positives = (
            outcomes[ExampleLabelType.CONFIRMED_CORRECT].results
            + outcomes[ExampleLabelType.CORRECTED].results
        )
        hard_negatives = outcomes[ExampleLabelType.CONFIRMED_INCORRECT].results
        context = RetrievalContext(
            trace_id=trace_id,
            scope=scope,
            examples=positives,
            hard_negatives=hard_negatives,
            hypotheses=(),
            index_version=index_version,
            dense_model_version=self._dense_model_version,
            sparse_model_version=self._sparse_model_version,
            rerank_model_version=self._rerank_model_version,
            prompt_version=self._prompt_version,
            retrieval_policy_version=self._policy.version,
            retrieved_at=datetime.now(UTC),
        )
        if persist_telemetry:
            await self._persist_trace(
                context,
                outcomes,
                stage,
                created_at,
                started_at,
                succeeded=True,
                error_code=None,
            )
        self._clear_trace(trace_id)
        return context

    async def retrieve_for_extraction(
        self,
        tenant_id: str,
        invoice: object | None,
        field_evidence: Sequence[FieldEvidence],
        *,
        persist_telemetry: bool = True,
        fail_on_error: bool = False,
        binding_evidence: Sequence[FieldBindingEvidence] = (),
        document_id: str | None = None,
        index_version: IndexVersion | None = None,
        excluded_document_ids: tuple[str, ...] = (),
        excluded_checksums: tuple[str, ...] = (),
        current_run_id: str | None = None,
    ) -> ReviewedExamplePromptContext | None:
        """Retrieve a bounded Prompt projection for current baseline field evidence."""

        normalized_tenant_id = tenant_id.strip()
        if not normalized_tenant_id or normalized_tenant_id != tenant_id:
            raise ValueError("tenant_id must be non-empty and normalized")
        fixed_binding = current_isolated_binding(tenant_id)
        if fixed_binding is not None and fixed_binding.get("memory_enabled") is False:
            return None
        if (
            fixed_binding is not None
            and fixed_binding.get("purpose") == "accuracy_validation"
            and fixed_binding.get("validation_kind") == "catalog"
        ):
            # 目录验收独立于案例索引；固定语义目录仍由字段绑定服务核验。
            return None
        if fixed_binding is not None:
            pinned = IndexVersion(str(fixed_binding["index_version"]))
            if index_version is not None and index_version != pinned:
                raise ResourceConflictError("Isolated retrieval index mismatch")
            index_version = pinned
            fail_on_error = True
        try:
            facts = self._query_facts_resolver.current_facts(invoice)
            active_catalog = await self._field_semantic_catalog.prompt_catalog(normalized_tenant_id)
            if facts is None and not binding_evidence:
                return None
            catalog_types = {item.document_type for item in active_catalog.definitions}
            if facts is None and len(catalog_types) != 1:
                return None
            document_type = facts.document_type if facts is not None else next(iter(catalog_types))
            active_index = index_version or (
                await self._projection_repository.get_active_version(normalized_tenant_id)
            )
            if active_index is None:
                return None
            fixed = None
            if self._index_manifests is not None:
                fixed = await self._index_manifests.require_ready(
                    normalized_tenant_id,
                    active_index,
                    self._schema_version,
                    document_type,
                )
                if fixed is not None:
                    active_catalog = await self._field_semantic_catalog.prompt_catalog(
                        normalized_tenant_id,
                        catalog_version=FieldSemanticCatalogVersion(fixed.version),
                    )
            source_versions = await self._projection_repository.indexed_catalog_versions(
                normalized_tenant_id,
                active_index,
                self._schema_version,
            )
            # 封存投影已固定成员和摘要；历史目录仍逐一校验，不能当作未核验回退。
            if len(source_versions) > 3 and fixed is None:
                raise ValueError("Active example index contains too many catalog scopes")
            active_paths = {item.canonical_field_path for item in active_catalog.definitions}
            compatible_versions: list[str] = []
            for source_version in source_versions:
                definitions = await self._field_semantic_catalog.list_definitions(
                    normalized_tenant_id,
                    document_type=document_type,
                    catalog_version=FieldSemanticCatalogVersion(source_version),
                )
                if {item.canonical_field_path for item in definitions} != active_paths:
                    raise ValueError("Indexed example catalog has incompatible fields")
                compatible_versions.append(source_version)
            compatible_versions.sort(
                key=lambda value: value != active_catalog.catalog_version.value,
            )
            if active_catalog.catalog_version.value not in compatible_versions:
                logger.info(
                    "example_retrieval_catalog_scope_fallback",
                    extra={
                        "tenant_id": normalized_tenant_id,
                        "active_catalog_version": active_catalog.catalog_version.value,
                        "indexed_catalog_count": len(compatible_versions),
                    },
                )
            not_before = (
                datetime.now(UTC) - timedelta(days=self._retention_days)
                if self._retention_days is not None
                else None
            )
            vendor_fingerprint = self._feature_fingerprint(
                normalized_tenant_id,
                "vendor",
                facts.vendor_features if facts is not None else {},
            )
            template_fingerprint = self._feature_fingerprint(
                normalized_tenant_id,
                "template",
                facts.template_features if facts is not None else {},
            )
            # 当前标签先产生字段候选；无需基线已有该字段值。
            evidence_by_path = {
                item.field_path: item for item in field_evidence if item.field_path in active_paths
            }
            for link in binding_evidence:
                for path in link.candidate_field_paths:
                    if path in active_paths and path not in evidence_by_path:
                        evidence_by_path[path] = FieldEvidence(
                            field_path=path,
                            page_number=link.page_number,
                            candidate_values=(),
                            source=EvidenceSource.VISUAL,
                            readability=Readability.MISSING,
                            ambiguous=True,
                            validation_signals=(),
                        )
            selected = self._select_evidence(tuple(evidence_by_path.values()))
            current_documents = tuple(
                sorted(
                    {link.document_id for link in binding_evidence}
                    | ({document_id} if document_id is not None else set())
                    | set(excluded_document_ids)
                )
            )
            if current_run_id is not None:
                current_documents = excluded_document_ids
            checksums: list[str] = list(excluded_checksums)
            if self._pattern_source is not None:
                for current_document in current_documents:

                    async def read_checksum(document: str = current_document) -> str | None:
                        assert self._pattern_source is not None
                        return await self._pattern_source.document_checksum(
                            normalized_tenant_id,
                            document,
                        )

                    checksum = (
                        await reuse_evidence(
                            normalized_tenant_id,
                            ("example_checksum", id(self._pattern_source), current_document),
                            read_checksum,
                        )
                        if self._optimization_enabled(normalized_tenant_id)
                        else await read_checksum()
                    )
                    if checksum is None:
                        # 缺来源校验不能进入可宣称收益的模式检索。
                        return None
                    checksums.append(checksum)
            limit = asyncio.Semaphore(self._extraction_max_concurrent_fields)

            if self._optimization_enabled(normalized_tenant_id):
                queries = []
                for evidence in selected:
                    semantic_query = self._semantic_query(
                        evidence,
                        active_catalog,
                        binding_evidence,
                    )
                    for source_version in compatible_versions:
                        scope = ExampleScope(
                            normalized_tenant_id,
                            document_type,
                            evidence.field_path,
                            self._schema_version,
                            source_version,
                        )
                        queries.append(
                            self._redactor.redact_query(
                                scope,
                                evidence,
                                vendor_fingerprint,
                                template_fingerprint,
                            )
                            + "\nCURRENT_FIELD_PATTERN\n"
                            + semantic_query
                        )
                await self._prewarm_dense(normalized_tenant_id, queries)

            async def retrieve_one(evidence: FieldEvidence) -> RetrievalContext | None:
                async with limit:
                    semantic_query = self._semantic_query(
                        evidence,
                        active_catalog,
                        binding_evidence,
                    )
                    for source_version in compatible_versions:
                        context = await self.retrieve(
                            HybridRetrievalInput(
                                tenant_id=normalized_tenant_id,
                                document_type=document_type,
                                field_path=evidence.field_path,
                                schema_version=self._schema_version,
                                catalog_version=source_version,
                                field_evidence=evidence,
                                vendor_fingerprint=vendor_fingerprint,
                                template_fingerprint=template_fingerprint,
                                not_before=not_before,
                                excluded_document_ids=current_documents,
                                excluded_checksums=tuple(checksums),
                                index_version=active_index,
                                semantic_query=semantic_query,
                                current_run_id=current_run_id,
                            ),
                            persist_telemetry=persist_telemetry,
                            fail_on_error=fail_on_error,
                        )
                        if context.examples or context.hard_negatives:
                            return context
                return None

            async with (
                verification_batch(normalized_tenant_id)
                if self._optimization_enabled(normalized_tenant_id)
                else nullcontext()
            ):
                tasks = tuple(asyncio.create_task(retrieve_one(evidence)) for evidence in selected)
                try:
                    contexts = await asyncio.gather(*tasks)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
            return self._to_prompt_context(tuple(item for item in contexts if item is not None))
        except Exception as exc:
            if fail_on_error or isinstance(exc, ResourceConflictError):
                raise
            logger.warning("Extraction example retrieval failed; continuing without reviewed cases")
            return None

    def _semantic_query(
        self,
        evidence: FieldEvidence,
        active_catalog: FieldSemanticPromptCatalog,
        binding_evidence: Sequence[FieldBindingEvidence],
    ) -> str:
        definition = next(
            (
                item
                for item in active_catalog.definitions
                if item.canonical_field_path == evidence.field_path
            ),
            None,
        )
        safe_labels: set[str] = set()
        safe_context: set[str] = set()
        relations: set[str] = set()
        for link in binding_evidence:
            if evidence.field_path not in link.candidate_field_paths or definition is None:
                continue
            for label in (definition.display_name, *definition.approved_aliases):
                if compact_field_label(label) == compact_field_label(link.observed_label):
                    safe_labels.add(label)
            for anchor in definition.context_anchors:
                if any(
                    compact_field_label(anchor) == compact_field_label(text)
                    for text in (
                        *link.nearby_text,
                        *(link.semantic_context.verified_labels if link.semantic_context else ()),
                    )
                ):
                    safe_context.add(anchor)
            relations.update(
                item.relation
                for item in link.association_candidates
                if item.field_path == evidence.field_path
            )
        shape = extract_value_shape(
            evidence.candidate_values[0] if len(evidence.candidate_values) == 1 else None,
        )
        return self._canonical(
            {
                "label_variants": sorted(safe_labels),
                "context_anchors": sorted(safe_context),
                "local_relations": sorted(relations),
                "value_shape": {
                    "value_type": shape.value_type,
                    "length_bucket": shape.length_bucket,
                    "character_classes": shape.character_classes,
                    "pattern_codes": shape.pattern_codes,
                },
            }
        )

    def _optimization_enabled(self, tenant_id: str) -> bool:
        return bool(
            getattr(self, "_execution_optimization_enabled", False)
            and optimization_enabled(tenant_id)
        )

    async def _excluded_source_ids(
        self,
        tenant_id: str,
        document_ids: tuple[str, ...],
        checksums: tuple[str, ...],
    ) -> tuple[str, ...]:
        async def load() -> tuple[str, ...]:
            return await self._projection_repository.excluded_source_example_ids(
                tenant_id,
                document_ids,
                checksums,
            )

        if not self._optimization_enabled(tenant_id):
            return await load()
        return await reuse_evidence(
            tenant_id,
            ("example_exclusions", id(self._projection_repository), document_ids, checksums),
            load,
        )

    def _dense_key(self, query: str) -> tuple[object, ...]:
        return (
            "example_dense",
            id(self._dense_embeddings),
            self._dense_model_version.value,
            query,
        )

    async def _dense_batch(self, queries: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if not queries:
            return ()
        embeddings = await self._dense_embeddings.embed(tuple(queries))
        if len(embeddings) != len(queries):
            raise ValueError("Dense embedding provider returned an invalid vector count")
        vectors = tuple(tuple(float(value) for value in row) for row in embeddings)
        dimensions = getattr(self._dense_embeddings, "DIMENSIONS", len(vectors[0]))
        if not dimensions or any(
            len(row) != dimensions or any(not math.isfinite(value) for value in row)
            for row in vectors
        ):
            raise ValueError("Dense embedding provider returned an invalid query vector")
        return vectors

    async def _optimized_dense(self, tenant_id: str, query: str) -> tuple[float, ...]:
        async def load() -> tuple[float, ...]:
            return (await self._dense_batch((query,)))[0]

        return await reuse_evidence(tenant_id, self._dense_key(query), load)

    async def _prewarm_dense(self, tenant_id: str, queries: Sequence[str]) -> None:
        unique = tuple(dict.fromkeys(queries))
        # 本地 Provider 每批最多 64 条；只传脱敏后的完整查询。
        for start in range(0, len(unique), 64):
            await self._prewarm_dense_batch(tenant_id, unique[start : start + 64])

    async def _prewarm_dense_batch(self, tenant_id: str, batch: Sequence[str]) -> None:
        missing: set[str] = set()
        batch_task: asyncio.Task[dict[str, tuple[float, ...]]] | None = None
        factories: set[asyncio.Task[Any]] = set()
        aborted = False

        async def load_batch() -> dict[str, tuple[float, ...]]:
            # 同轮 factory 先登记缺失项，缓存命中不会进入 Provider 批次。
            await asyncio.sleep(0)
            queries_to_embed = tuple(query for query in batch if query in missing)
            vectors = await self._dense_batch(queries_to_embed)
            return dict(zip(queries_to_embed, vectors, strict=True))

        async def warm(query: str) -> None:
            async def load() -> tuple[float, ...]:
                nonlocal batch_task
                if aborted:
                    raise asyncio.CancelledError
                task = asyncio.current_task()
                assert task is not None
                factories.add(task)
                missing.add(query)
                if batch_task is None:
                    batch_task = asyncio.create_task(load_batch())
                return (await batch_task)[query]

            await reuse_evidence(tenant_id, self._dense_key(query), load)

        tasks = tuple(asyncio.create_task(warm(query)) for query in batch)
        group = asyncio.gather(*tasks)
        try:
            await asyncio.shield(group)
        except BaseException:
            aborted = True
            # 等待者先保留，使 reuse_evidence 能观察 factory 取消并删除失败缓存。
            for task in factories:
                task.cancel()
            if batch_task is not None:
                batch_task.cancel()
            await asyncio.gather(*factories, return_exceptions=True)
            if batch_task is not None:
                await asyncio.gather(batch_task, return_exceptions=True)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(group, return_exceptions=True)
            raise

    async def _retrieve_category(
        self,
        *,
        scope: ExampleScope,
        query: str,
        dense_embedding: tuple[float, ...],
        sparse_embedding: SparseVector | None,
        index_version: IndexVersion,
        label_type: ExampleLabelType,
        template_fingerprint: str | None,
        not_before: datetime | None,
        excluded_document_ids: tuple[str, ...] = (),
        excluded_checksums: tuple[str, ...] = (),
        current_shape: object | None = None,
        current_run_id: str | None = None,
    ) -> _CategoryOutcome:
        policy = self._policy.for_field(scope.field_path, label_type)
        search_started = time.perf_counter()
        excluded_ids = (
            await self._excluded_source_ids(
                scope.tenant_id,
                excluded_document_ids,
                excluded_checksums,
            )
            if excluded_document_ids or excluded_checksums
            else ()
        )
        recalled = await self._index_store.hybrid_search(
            scope,
            query,
            dense_embedding,
            sparse_embedding,
            index_version,
            HybridSearchOptions(
                label_types=(label_type,),
                limit=policy.candidate_k,
                fusion_strategy=self._policy.fusion_strategy,
                dense_weight=policy.dense_weight,
                sparse_weight=policy.sparse_weight,
                template_fingerprint=template_fingerprint,
                not_before=not_before,
                excluded_example_ids=excluded_ids,
            ),
        )
        approved_ids = set(
            await self._admissions.filter_approved_example_ids(
                scope.tenant_id,
                tuple(item.candidate.example_id for item in recalled),
            )
        )
        valid_recalled = []
        source_examples = (
            {
                item.example_id: item
                for item in await self._projection_repository.get_many(
                    scope,
                    tuple(
                        item.candidate.example_id
                        for item in recalled
                        if item.candidate.example_id in approved_ids
                    ),
                )
            }
            if recalled
            else {}
        )
        admissions = None
        if self._optimization_enabled(scope.tenant_id) and current_run_id is not None:
            example_ids = tuple(
                dict.fromkeys(
                    item.candidate.example_id
                    for item in recalled
                    if item.candidate.example_id in approved_ids
                    and item.candidate.example_id in source_examples
                )
            )
            admissions = (
                {
                    item.example_id: item
                    for item in await self._admissions.get_many(scope.tenant_id, example_ids)
                    if item.tenant_id == scope.tenant_id
                }
                if example_ids
                else {}
            )
        for item in recalled:
            pattern = pattern_from_index_text(item.candidate.redacted_index_text)
            if (
                item.candidate.scope != scope
                or item.candidate.index_version != index_version
                or item.candidate.label_type is not label_type
                or item.candidate.example_id not in approved_ids
                or pattern is None
                or pattern.field_path != scope.field_path
                or pattern.schema_version != scope.schema_version
                or pattern.catalog_version != scope.catalog_version
                or pattern.source_document_id in excluded_document_ids
                or pattern.source_checksum in excluded_checksums
            ):
                continue
            source_example = source_examples.get(item.candidate.example_id)
            if (
                self._pattern_source is None
                or source_example is None
                or not source_example.is_reviewed
                or not source_example.is_valid
                or source_example.scope != scope
                or source_example.label_type is not label_type
                or source_example.document_id != pattern.source_document_id
                or source_example.run_id != pattern.source_run_id
            ):
                continue
            original_pattern = await self._pattern_source.resolve_pattern(
                source_example,
                index_version=index_version,
            )
            prior_verified = True
            if current_run_id is not None:
                admission = (
                    admissions.get(source_example.example_id)
                    if admissions is not None
                    else await self._admissions.get(scope.tenant_id, source_example.example_id)
                )
                prior_verified = bool(
                    admission is not None
                    and admission.eligible_for_long_term_retrieval
                    and await self._pattern_source.precedes_run(
                        source_example,
                        current_run_id,
                        admission.updated_at,
                    )
                )
            if original_pattern == pattern and prior_verified:
                valid_recalled.append(item)
        recalled = tuple(valid_recalled)
        hybrid_search_ms = self._elapsed_ms(search_started)
        dense_count = sum(RetrievalRecallSource.DENSE in item.recall_sources for item in recalled)
        sparse_count = sum(RetrievalRecallSource.SPARSE in item.recall_sources for item in recalled)
        candidates = self._deduplicate(recalled, label_type)
        if label_type is ExampleLabelType.CORRECTED:
            candidates = tuple(
                item for item in candidates if item.candidate.redacted_correction_reason is not None
            )
        if not candidates:
            return _CategoryOutcome(
                results=(),
                dense_candidate_count=dense_count,
                sparse_candidate_count=sparse_count,
                rerank_candidate_count=0,
                hybrid_search_ms=hybrid_search_ms,
                rerank_ms=0.0,
            )
        rerank_started = time.perf_counter()
        reranked = await self._reranker.rerank(
            query,
            tuple(item.candidate for item in candidates),
            len(candidates),
        )
        rerank_ms = self._elapsed_ms(rerank_started)
        by_id = {item.candidate.example_id: item for item in candidates}
        rerank_ids = tuple(example_id for example_id, _ in reranked)
        if len(rerank_ids) != len(set(rerank_ids)) or any(
            example_id not in by_id for example_id in rerank_ids
        ):
            raise ValueError("Reranker returned invalid reviewed-example identifiers")
        selected: list[RetrievedExample] = []
        # 形态仅用于同等语义重排分的候选排序，不改变既有接受阈值。
        from invoice_intelligence.domain.field_patterns import ValueShape

        def shape_rank(example_id: str) -> float:
            pattern = pattern_from_index_text(by_id[example_id].candidate.redacted_index_text)
            return (
                shape_similarity(current_shape, pattern.value_shape)
                if isinstance(current_shape, ValueShape) and pattern is not None
                else 0.5
            )

        reranked = tuple(sorted(reranked, key=lambda pair: (-pair[1], -shape_rank(pair[0]))))
        for example_id, relevance_score in reranked:
            if relevance_score < policy.min_relevance_score:
                continue
            item = by_id[example_id]
            selected.append(
                replace(
                    item,
                    score=replace(
                        item.score,
                        rerank=relevance_score,
                        value_shape=shape_rank(example_id),
                    ),
                    rank=len(selected) + 1,
                )
            )
            if len(selected) >= policy.top_k:
                break
        return _CategoryOutcome(
            results=tuple(selected),
            dense_candidate_count=dense_count,
            sparse_candidate_count=sparse_count,
            rerank_candidate_count=len(candidates),
            hybrid_search_ms=hybrid_search_ms,
            rerank_ms=rerank_ms,
        )

    def _select_evidence(
        self,
        evidence: Sequence[FieldEvidence],
    ) -> tuple[FieldEvidence, ...]:
        prioritized = sorted(
            evidence,
            key=lambda item: (
                0
                if (
                    item.ambiguous
                    or item.readability is not Readability.READABLE
                    or len(item.candidate_values) != 1
                )
                else 1,
                item.field_path,
            ),
        )
        return tuple(prioritized[: self._max_fields])

    def _feature_fingerprint(
        self,
        tenant_id: str,
        feature_kind: str,
        features: Mapping[str, object],
    ) -> str | None:
        if not features:
            return None
        canonical = json.dumps(
            dict(features),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        digest = sha256(
            (
                f"{self._feature_fingerprint_salt}\0tenant:{tenant_id}\0{feature_kind}\0{canonical}"
            ).encode()
        ).hexdigest()
        return f"sha256:{digest}"

    def _to_prompt_context(
        self,
        contexts: tuple[RetrievalContext, ...],
    ) -> ReviewedExamplePromptContext | None:
        correct: list[ReviewedExamplePromptReference] = []
        corrected: list[ReviewedExamplePromptReference] = []
        negatives: list[ReviewedExamplePromptReference] = []
        for context in contexts:
            for item in context.examples:
                reference = self._prompt_reference(item)
                if reference.label_type is ExampleLabelType.CONFIRMED_CORRECT:
                    correct.append(reference)
                elif reference.label_type is ExampleLabelType.CORRECTED:
                    corrected.append(reference)
            negatives.extend(self._prompt_reference(item) for item in context.hard_negatives)
        if not contexts:
            return None
        return ReviewedExamplePromptContext(
            trace_ids=tuple(context.trace_id for context in contexts),
            verified_correct_examples=tuple(correct),
            reviewed_correction_examples=tuple(corrected),
            reviewed_negative_examples=tuple(negatives),
            conflicting_field_paths=self._conflicting_fields(contexts),
            retrieval_policy_version=self._policy.version,
        )

    @staticmethod
    def _prompt_reference(item: RetrievedExample) -> ReviewedExamplePromptReference:
        candidate = item.candidate
        return ReviewedExamplePromptReference(
            example_id=candidate.example_id,
            document_type=candidate.scope.document_type,
            field_path=candidate.scope.field_path,
            schema_version=candidate.scope.schema_version,
            label_type=candidate.label_type,
            model_value=None,
            reviewed_value=None,
            correction_reason=(
                "reviewed_correction" if candidate.redacted_correction_reason is not None else None
            ),
            index_version=candidate.index_version,
            field_pattern=pattern_from_index_text(candidate.redacted_index_text),
            value_shape_score=item.score.value_shape,
        )

    @classmethod
    def _conflicting_fields(
        cls,
        contexts: tuple[RetrievalContext, ...],
    ) -> tuple[str, ...]:
        conflicts: set[str] = set()
        for context in contexts:

            def pattern_key(item: RetrievedExample) -> str | None:
                pattern = pattern_from_index_text(item.candidate.redacted_index_text)
                if pattern is None:
                    return None
                return cls._canonical(
                    {
                        "labels": sorted(pattern.label_variants),
                        "anchors": sorted(pattern.context_anchors),
                        "shape": {
                            "type": pattern.value_shape.value_type,
                            "length": pattern.value_shape.length_bucket,
                            "classes": pattern.value_shape.character_classes,
                            "codes": pattern.value_shape.pattern_codes,
                        },
                        "relations": sorted(pattern.local_relations),
                        "roles": sorted(pattern.role_support),
                        "conflicts": sorted(pattern.role_conflicts),
                    }
                )

            positive_patterns = {
                key for item in context.examples if (key := pattern_key(item)) is not None
            }
            negative_patterns = {
                key for item in context.hard_negatives if (key := pattern_key(item)) is not None
            }
            if positive_patterns & negative_patterns:
                conflicts.add(context.scope.field_path)
            reviewed_by_model_value: dict[str, set[str]] = {}
            positive_values: set[str] = set()
            for item in context.examples:
                candidate = item.candidate
                if (
                    candidate.redacted_model_value is None
                    and candidate.redacted_reviewed_value is None
                ):
                    continue
                model_key = cls._canonical(candidate.redacted_model_value)
                reviewed_key = cls._canonical(candidate.redacted_reviewed_value)
                reviewed_by_model_value.setdefault(model_key, set()).add(reviewed_key)
                positive_values.add(reviewed_key)
            negative_values = {
                cls._canonical(item.candidate.redacted_model_value)
                for item in context.hard_negatives
                if item.candidate.redacted_model_value is not None
            }
            if any(
                len(values) > 1 for values in reviewed_by_model_value.values()
            ) or not positive_values.isdisjoint(negative_values):
                conflicts.add(context.scope.field_path)
        return tuple(sorted(conflicts))

    @staticmethod
    def _canonical(value: object) -> str:
        return json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    async def _rewrite_or_original(self, query: str, scope: ExampleScope) -> str:
        if self._query_rewriter is None:
            return query
        key = (
            "example_query_rewrite",
            id(self),
            scope.tenant_id,
            scope.document_type,
            scope.field_path,
            scope.schema_version,
            scope.catalog_version,
            query,
        )
        hit, value = cached_evaluation_value(key)
        if hit:
            return cast(str, value)
        try:
            rewritten = await self._query_rewriter.rewrite(query, scope)
            if rewritten.redacted_source_query != query:
                raise ValueError("Query rewriter changed the source-query identity")
            result = "\n".join(
                (
                    query,
                    "QUERY_REWRITE_HINT",
                    "REWRITTEN_RETRIEVAL_QUERY",
                    rewritten.rewritten_query,
                    "EXPANSION_TERMS",
                    json.dumps(
                        rewritten.expansion_terms,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                )
            )
            remember_evaluation_value(key, result)
            return result
        except Exception as exc:
            if should_abort_evaluation(exc):
                raise
            logger.warning("Reviewed-example query rewrite failed; using redacted source query")
            return query

    async def _embed_dense(self, query: str) -> tuple[float, ...]:
        key = ("example_dense", id(self), query)
        hit, value = cached_evaluation_value(key)
        if hit:
            return cast(tuple[float, ...], value)
        embeddings = await self._dense_embeddings.embed((query,))
        if len(embeddings) != 1 or not embeddings[0]:
            raise ValueError("Dense embedding provider returned an invalid query vector")
        result = tuple(float(item) for item in embeddings[0])
        remember_evaluation_value(key, result)
        return result

    async def _embed_sparse(self, query: str) -> SparseVector | None:
        if self._sparse_embeddings is None:
            return None
        embeddings = await self._sparse_embeddings.embed((query,))
        if len(embeddings) != 1:
            raise ValueError("Sparse embedding provider returned an invalid query vector")
        return tuple(
            sorted(
                ((int(index), float(weight)) for index, weight in embeddings[0]),
                key=lambda item: item[0],
            )
        )

    @staticmethod
    def _deduplicate(
        recalled: tuple[RetrievedExample, ...],
        label_type: ExampleLabelType,
    ) -> tuple[RetrievedExample, ...]:
        by_id: dict[str, RetrievedExample] = {}
        for item in recalled:
            if item.candidate.label_type is not label_type:
                raise ValueError("Index returned a reviewed example outside its label filter")
            example_id = item.candidate.example_id
            existing = by_id.get(example_id)
            if existing is None:
                by_id[example_id] = item
                continue
            if existing.candidate != item.candidate:
                raise ValueError("Duplicate index hits disagree on candidate content")
            sources = set(existing.recall_sources) | set(item.recall_sources)
            by_id[example_id] = replace(
                existing,
                score=RetrievalScore(
                    dense=_max_optional(existing.score.dense, item.score.dense),
                    sparse=_max_optional(existing.score.sparse, item.score.sparse),
                    fusion=_max_optional(existing.score.fusion, item.score.fusion),
                    rerank=None,
                ),
                rank=min(existing.rank, item.rank),
                recall_sources=tuple(
                    source for source in _RECALL_SOURCE_ORDER if source in sources
                ),
            )
        return tuple(sorted(by_id.values(), key=lambda item: item.rank))

    def _empty_context(
        self,
        trace_id: str,
        scope: ExampleScope,
        index_version: IndexVersion | None,
    ) -> RetrievalContext:
        return RetrievalContext(
            trace_id=trace_id,
            scope=scope,
            examples=(),
            hard_negatives=(),
            hypotheses=(),
            index_version=index_version,
            dense_model_version=self._dense_model_version,
            sparse_model_version=self._sparse_model_version,
            rerank_model_version=self._rerank_model_version,
            prompt_version=self._prompt_version,
            retrieval_policy_version=self._policy.version,
            retrieved_at=datetime.now(UTC),
        )

    async def _persist_trace(
        self,
        context: RetrievalContext,
        outcomes: Mapping[ExampleLabelType, _CategoryOutcome],
        stage: Mapping[str, float],
        created_at: datetime,
        started_at: float,
        *,
        succeeded: bool,
        error_code: str | None,
    ) -> None:
        if self._telemetry_repository is None:
            return
        positive_ids = tuple(item.candidate.example_id for item in context.examples)
        negative_ids = tuple(item.candidate.example_id for item in context.hard_negatives)
        result_count = len(positive_ids) + len(negative_ids)
        remote = (
            self._telemetry_context.snapshot(context.trace_id)
            if self._telemetry_context is not None
            else None
        )
        trace = RetrievalTrace(
            trace_id=context.trace_id,
            tenant_id=context.scope.tenant_id,
            document_type=context.scope.document_type,
            field_path=context.scope.field_path,
            schema_version=context.scope.schema_version,
            index_version=context.index_version,
            dense_model_version=context.dense_model_version,
            sparse_model_version=context.sparse_model_version,
            rerank_model_version=context.rerank_model_version,
            prompt_version=context.prompt_version,
            retrieval_policy_version=context.retrieval_policy_version,
            threshold_version=self._threshold_version,
            stage_metrics=RetrievalStageMetrics(
                redaction_ms=stage["redaction_ms"],
                index_lookup_ms=stage["index_lookup_ms"],
                rewrite_ms=stage["rewrite_ms"],
                dense_embedding_ms=stage["dense_embedding_ms"],
                sparse_embedding_ms=stage["sparse_embedding_ms"],
                hybrid_search_ms=stage["hybrid_search_ms"],
                rerank_ms=stage["rerank_ms"],
                total_ms=self._elapsed_ms(started_at),
            ),
            dense_candidate_count=sum(item.dense_candidate_count for item in outcomes.values()),
            sparse_candidate_count=sum(item.sparse_candidate_count for item in outcomes.values()),
            rerank_candidate_count=sum(item.rerank_candidate_count for item in outcomes.values()),
            positive_result_count=len(positive_ids),
            negative_result_count=len(negative_ids),
            positive_example_ids=positive_ids,
            negative_example_ids=negative_ids,
            empty_retrieval=result_count == 0,
            positive_hit_rate=(len(positive_ids) / result_count if result_count else 0.0),
            negative_hit_rate=(len(negative_ids) / result_count if result_count else 0.0),
            review_required=None,
            remote_model_error_count=remote.error_count if remote is not None else 0,
            input_tokens=remote.input_tokens if remote is not None else None,
            output_tokens=remote.output_tokens if remote is not None else None,
            estimated_cost=remote.estimated_cost if remote is not None else None,
            succeeded=succeeded,
            error_code=error_code,
            created_at=created_at,
            completed_at=datetime.now(UTC),
        )
        try:
            await self._telemetry_repository.save_trace(trace)
        except Exception:
            logger.warning("Unable to persist reviewed-example retrieval telemetry")
        else:
            logger.info(
                "reviewed_example_retrieval",
                extra={
                    "trace_id": trace.trace_id,
                    "tenant_id": trace.tenant_id,
                    "document_type": trace.document_type,
                    "field_path": trace.field_path,
                    "schema_version": trace.schema_version,
                    "index_version": (trace.index_version.value if trace.index_version else None),
                    "dense_candidate_count": trace.dense_candidate_count,
                    "sparse_candidate_count": trace.sparse_candidate_count,
                    "empty_retrieval": trace.empty_retrieval,
                    "succeeded": trace.succeeded,
                },
            )

    @staticmethod
    def _elapsed_ms(started_at: float) -> float:
        return max(0.0, (time.perf_counter() - started_at) * 1000)

    @staticmethod
    def _safe_error_code(error: Exception) -> str:
        name = type(error).__name__.strip() or "RetrievalError"
        return f"retrieval_{name[:112]}"

    def _clear_trace(self, trace_id: str) -> None:
        if self._telemetry_context is not None:
            self._telemetry_context.clear(trace_id)


def _max_optional(left: float | None, right: float | None) -> float | None:
    values = tuple(value for value in (left, right) if value is not None)
    return max(values) if values else None
