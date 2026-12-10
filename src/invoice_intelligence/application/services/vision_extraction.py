"""Vision extraction orchestration use case."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from io import BytesIO
from statistics import median
from typing import Any, Literal, TypeVar, cast
from uuid import uuid4

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model

from invoice_intelligence.application.errors import (
    DocumentIntegrityError,
    ResourceConflictError,
)
from invoice_intelligence.application.ports.catalog_publication import CatalogReleaseReader
from invoice_intelligence.application.ports.document_processor import DocumentProcessor
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.examples import IndexProjectionRepository
from invoice_intelligence.application.ports.file_storage import FileStorage
from invoice_intelligence.application.ports.invoice_batches import InvoiceBatchRepository
from invoice_intelligence.application.ports.memory import CorrectionScopeResolver
from invoice_intelligence.application.ports.memory_effectiveness import (
    MemoryEffectivenessRepository,
)
from invoice_intelligence.application.ports.observability import PrivacyTelemetry, TraceStage
from invoice_intelligence.application.ports.validation import (
    ImageQualityAnalyzer,
    OCRReadinessProbe,
    OCRValidationProvider,
    RawOCRProvider,
)
from invoice_intelligence.application.ports.vision_extraction import VisionExtractionProvider
from invoice_intelligence.application.services.document_artifacts import DocumentArtifactService
from invoice_intelligence.application.services.evaluation_provider_failure import (
    should_abort_evaluation,
)
from invoice_intelligence.application.services.extraction_binding_context import (
    current_isolated_binding,
)
from invoice_intelligence.application.services.extraction_validation import (
    current_label_location_anchor,
    current_reread_eligibility,
)
from invoice_intelligence.application.services.field_pattern_matching import (
    FieldPatternMatchingService,
)
from invoice_intelligence.application.services.field_semantic_binding import (
    FieldLabelMatchingBudget,
    FieldSemanticBindingRequest,
    FieldSemanticBindingService,
)
from invoice_intelligence.application.services.field_semantic_catalog import (
    FieldSemanticCatalog,
)
from invoice_intelligence.application.services.memory_benefit_summary import (
    MIN_PAIRED_CASES,
    MIN_TEMPLATE_GROUPS,
)
from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.application.services.multi_source_ocr_comparison import (
    DeterministicMultiSourceOCRComparisonService,
    OCRComparisonPolicy,
    normalize_ocr_text,
)
from invoice_intelligence.application.services.text_review_observation import note_text_review
from invoice_intelligence.domain.document import (
    DocumentProcessingLimits,
    DocumentReference,
    UploadDocument,
    VisionImage,
)
from invoice_intelligence.domain.examples import ReviewedExamplePromptContext
from invoice_intelligence.domain.extraction import (
    CurrentRegionHint,
    EvidenceSource,
    ExtractionAnomaly,
    ExtractionResult,
    FieldEvidence,
    OCRComparisonOutcome,
    OCRFieldObservation,
    OCRProviderStatus,
    PromptContextBudget,
    RawOCRObservation,
    RawOCRResult,
    Readability,
    VisionPromptContext,
)
from invoice_intelligence.domain.field_semantics import (
    FieldBindingEvidence,
    FieldBindingStatus,
    FieldSemanticDefinition,
)

InvoiceT = TypeVar("InvoiceT")
_LOGGER = logging.getLogger(__name__)
_SAFE_COMPARISON_REASONS = frozenset(
    {
        "ocr_comparison.automatic_fill_forbidden",
        "ocr_comparison.corroborated",
        "ocr_comparison.field_binding_unavailable",
        "ocr_comparison.field_binding_unresolved",
        "ocr_comparison.field_risk_requires_review",
        "ocr_comparison.insufficient_comparable_evidence",
        "ocr_comparison.majority_vote_forbidden",
        "ocr_comparison.ocr_only",
        "ocr_comparison.ocr_unavailable",
        "ocr_comparison.positive_validation_only",
        "ocr_comparison.provider_partial_unavailable",
        "ocr_comparison.safe_degradation",
        "ocr_comparison.source_conflict",
        "ocr_comparison.value_normalization_unresolved",
        "ocr_comparison.value_position_unresolved",
        "ocr_comparison.vision_candidates_unresolved",
        "ocr_comparison.vision_field_binding_unavailable",
        "ocr_comparison.vision_only",
    }
)


class VisionExtractionService[InvoiceT]:
    """Load a validated document and delegate bounded images to a provider."""

    def __init__(
        self,
        file_storage: FileStorage,
        document_processor: DocumentProcessor,
        provider: VisionExtractionProvider,
        image_quality_analyzer: ImageQualityAnalyzer,
        limits: DocumentProcessingLimits,
        field_semantic_catalog: FieldSemanticCatalog[InvoiceT],
        correction_scope_resolver: CorrectionScopeResolver,
        schema_version: str,
        field_semantic_binding_service: FieldSemanticBindingService[InvoiceT] | None = None,
        ocr_provider: OCRValidationProvider | None = None,
        raw_ocr_provider: RawOCRProvider | None = None,
        raw_ocr_providers: Sequence[RawOCRProvider] = (),
        reuse_saved_ocr: bool = False,
        ocr_readiness: OCRReadinessProbe | None = None,
        ocr_comparison_service: (
            DeterministicMultiSourceOCRComparisonService[InvoiceT] | None
        ) = None,
        prompt_context_budget: PromptContextBudget | None = None,
        privacy_telemetry: PrivacyTelemetry | None = None,
        artifact_service: DocumentArtifactService | None = None,
        targeted_reread_mode: Literal["off", "shadow", "apply"] = "off",
        pattern_mode: Literal["off", "shadow", "apply"] | None = None,
        pattern_validation_tenants: tuple[str, ...] = (),
        pattern_release_objects: dict[str, tuple[str, str]] | None = None,
        release_reader: CatalogReleaseReader | None = None,
        accuracy_publication: Any = None,
        run_evidence: Any = None,
        benefit_repository: MemoryEffectivenessRepository | None = None,
        example_index_repository: IndexProjectionRepository | None = None,
        runtime_model_version: str | None = None,
        runtime_prompt_version: str | None = None,
        batch_repository: InvoiceBatchRepository | None = None,
        document_repository: DocumentReferenceRepository | None = None,
        batch_min_width: int = 800,
        batch_min_height: int = 600,
        batch_min_clarity: float = 0.45,
        model_call_recorder: ModelCallRecorder | None = None,
        label_matching_max_calls_per_run: int = 8,
        pattern_matching_service: FieldPatternMatchingService | None = None,
        controlled_text_review_mode: Literal["off", "shadow", "enabled"] = "off",
        controlled_text_review: Any = None,
        validate_baseline: Any = None,
    ) -> None:
        if not schema_version.strip() or schema_version != schema_version.strip():
            raise ValueError("schema_version must be non-empty and normalized")
        self._file_storage = file_storage
        self._document_processor = document_processor
        self._provider = provider
        self._image_quality_analyzer = image_quality_analyzer
        self._limits = limits
        self._ocr_provider = ocr_provider
        providers = tuple(raw_ocr_providers)
        if raw_ocr_provider is not None:
            providers = (raw_ocr_provider, *providers)
        if len({id(provider) for provider in providers}) != len(providers):
            raise ValueError("raw_ocr_providers must not contain duplicate instances")
        self._raw_ocr_providers = providers
        self._reuse_saved_ocr = reuse_saved_ocr
        self._ocr_readiness = ocr_readiness
        self._ocr_comparison_service = ocr_comparison_service
        self._field_semantic_catalog = field_semantic_catalog
        self._correction_scope_resolver = correction_scope_resolver
        self._schema_version = schema_version
        self._field_semantic_binding_service = field_semantic_binding_service
        self._prompt_context_budget = prompt_context_budget or PromptContextBudget()
        self._privacy_telemetry = privacy_telemetry
        self._artifact_service = artifact_service
        if targeted_reread_mode not in {"off", "shadow", "apply"}:
            raise ValueError("targeted_reread_mode must be off, shadow, or apply")
        self._targeted_reread_mode = targeted_reread_mode
        self._pattern_mode = pattern_mode
        self._pattern_validation_tenants = pattern_validation_tenants
        self._pattern_release_objects = pattern_release_objects or {}
        self._release_reader = release_reader
        self._accuracy_publication = accuracy_publication
        self._run_evidence = run_evidence
        self._benefit_repository = benefit_repository
        self._example_index_repository = example_index_repository
        self._runtime_model_version = runtime_model_version
        self._runtime_prompt_version = runtime_prompt_version
        self._batch_repository = batch_repository
        self._document_repository = document_repository
        self._batch_min_width = batch_min_width
        self._batch_min_height = batch_min_height
        self._batch_min_clarity = batch_min_clarity
        self._model_calls = model_call_recorder
        if label_matching_max_calls_per_run < 0:
            raise ValueError("label_matching_max_calls_per_run must be non-negative")
        self._label_matching_max_calls_per_run = label_matching_max_calls_per_run
        self._pattern_matching_service = pattern_matching_service
        if controlled_text_review_mode not in {"off", "shadow", "enabled"}:
            raise ValueError("Invalid controlled text review mode")
        self._controlled_text_review_mode = controlled_text_review_mode
        self._controlled_text_review = controlled_text_review
        self._validate_baseline = validate_baseline

    async def extract(
        self,
        document: DocumentReference,
        output_schema: type[InvoiceT],
        tenant_id: str,
        prompt_context: VisionPromptContext | None = None,
        trace_id: str | None = None,
        *,
        include_ocr: bool = True,
        persist_artifacts: bool = True,
        targeted_reread_mode: Literal["off", "shadow", "apply"] | None = None,
        vision_baseline_sink: Callable[[ExtractionResult[InvoiceT]], None] | None = None,
    ) -> ExtractionResult[InvoiceT]:
        """Verify stored bytes, normalize pages, and request structured extraction."""

        if targeted_reread_mode not in {None, "off", "shadow", "apply"}:
            raise ValueError("targeted_reread_mode must be off, shadow, or apply")
        label_matching_budget = FieldLabelMatchingBudget(self._label_matching_max_calls_per_run)
        resolved_trace_id = trace_id or uuid4().hex
        with self._span(
            resolved_trace_id,
            tenant_id,
            TraceStage.DOCUMENT_PREPROCESSING,
            "prepare_vision_input",
            {"document_id": document.document_id},
        ):
            content = await self._file_storage.read(document.storage_uri)
            actual_checksum = sha256(content).hexdigest()
            if not compare_digest(actual_checksum, document.checksum):
                raise DocumentIntegrityError(
                    "Stored document checksum does not match ingestion metadata"
                )

            inspected = await self._document_processor.inspect(
                UploadDocument(
                    filename=None,
                    declared_mime_type=document.mime_type,
                    content=content,
                ),
                self._limits,
            )
            source_context = (
                await self._batch_repository.source_for_child(document.document_id, tenant_id)
                if self._batch_repository is not None
                else None
            )
            render_limits = (
                replace(
                    self._limits,
                    pdf_render_dpi=(
                        300
                        if any(
                            page.get("render_attempts") == 2
                            for page in source_context["derived_pages"]
                        )
                        else min(self._limits.pdf_render_dpi, 300)
                    ),
                )
                if source_context is not None
                else self._limits
            )
            images = await self._document_processor.to_vision_images(
                content=content,
                inspected=inspected,
                limits=render_limits,
            )
            ocr_images = images
            if (
                include_ocr
                and inspected.mime_type.startswith("image/")
                and render_limits.image_preprocessing_enabled
            ):
                try:
                    unenhanced = await self._document_processor.to_vision_images(
                        content=content,
                        inspected=inspected,
                        limits=replace(render_limits, image_preprocessing_enabled=False),
                    )
                    unenhanced_geometry = tuple(
                        (page.page_number, page.width, page.height) for page in unenhanced
                    )
                    vision_geometry = tuple(
                        (page.page_number, page.width, page.height) for page in images
                    )
                    if unenhanced_geometry == vision_geometry:
                        ocr_images = unenhanced
                    else:
                        _LOGGER.warning(
                            "ocr_unenhanced_image_unusable",
                            extra={
                                "document_id": document.document_id,
                                "outcome": "geometry_mismatch",
                            },
                        )
                except Exception as exc:
                    _LOGGER.warning(
                        "ocr_unenhanced_image_unusable",
                        extra={
                            "document_id": document.document_id,
                            "error_type": type(exc).__name__,
                        },
                    )
            _LOGGER.info(
                "ocr_image_source_selected",
                extra={
                    "document_id": document.document_id,
                    "outcome": "unenhanced" if ocr_images is not images else "vision_image",
                },
            )
            if persist_artifacts and self._artifact_service is not None:
                try:
                    await self._artifact_service.store_rendered(
                        tenant_id,
                        document.document_id,
                        images,
                        "pillow-mupdf-render-v1",
                    )
                except Exception as exc:
                    _LOGGER.warning(
                        "rendered_artifact_storage_degraded",
                        extra={"error_type": type(exc).__name__},
                    )
            page_quality = await self._image_quality_analyzer.analyze(images)
            if source_context is not None:
                native = source_context["derived_pages"]
                if len(native) != len(page_quality):
                    raise DocumentIntegrityError("Batch source page metadata is incomplete")
                page_quality = tuple(
                    replace(
                        page,
                        width=min(page.width, int(meta.get("native_width", page.width))),
                        height=min(page.height, int(meta.get("native_height", page.height))),
                        clarity_score=min(
                            page.clarity_score,
                            float(meta.get("native_clarity_milli", 1000)) / 1000,
                        ),
                    )
                    for page, meta in zip(page_quality, native, strict=True)
                )
        batch_quality_blockers = tuple(
            code
            for code, failed in (
                (
                    "batch_native_resolution_low",
                    any(
                        page.width < self._batch_min_width or page.height < self._batch_min_height
                        for page in page_quality
                    ),
                ),
                (
                    "batch_clarity_low",
                    any(page.clarity_score < self._batch_min_clarity for page in page_quality),
                ),
            )
            if source_context is not None and failed
        )
        saved_ocr = ()
        if include_ocr and self._reuse_saved_ocr and self._artifact_service is not None:
            saved_ocr, _ = await self._artifact_service.load_saved_ocr(
                tenant_id,
                document.document_id,
                created_before=datetime.now(UTC),
            )
            pages = {image.page_number: image for image in ocr_images}
            if any(
                item.page_number not in pages
                or item.bounding_box is not None
                and (
                    min(item.bounding_box) < 0
                    or item.bounding_box[2] > pages[item.page_number].width
                    or item.bounding_box[3] > pages[item.page_number].height
                )
                for item in saved_ocr
            ):
                raise ResourceConflictError("Saved OCR page geometry mismatch")
        source_ocr_task = (
            asyncio.create_task(
                self._observe_batch_source(
                    source_context,
                    images,
                    tenant_id,
                    document.document_id,
                )
            )
            if source_context is not None
            and "batch_clarity_low" in batch_quality_blockers
            and include_ocr
            and not saved_ocr
            and self._raw_ocr_providers
            and self._document_repository is not None
            else None
        )
        if source_context is not None:
            _LOGGER.info(
                "batch_crop_quality",
                extra={
                    "document_id": document.document_id,
                    "blocker_codes": batch_quality_blockers,
                    "native_sizes": tuple((page.width, page.height) for page in page_quality),
                    "render_attempts": tuple(
                        item.get("render_attempts", 1) for item in source_context["derived_pages"]
                    ),
                },
            )
        _LOGGER.info(
            "vision_input_quality",
            extra={
                "document_id": document.document_id,
                "page_count": len(images),
                "page_quality": tuple(
                    {
                        "page_number": item.page_number,
                        "width": item.width,
                        "height": item.height,
                        "clarity_score": item.clarity_score,
                    }
                    for item in page_quality
                ),
            },
        )
        legacy_ocr_task = (
            asyncio.create_task(
                self._observe_legacy_ocr_traced(
                    ocr_images, output_schema, resolved_trace_id, tenant_id
                )
            )
            if include_ocr and not saved_ocr and self._ocr_provider is not None
            else None
        )
        raw_ocr_tasks = tuple(
            asyncio.create_task(
                self._observe_raw_ocr_traced(provider, ocr_images, resolved_trace_id, tenant_id)
            )
            for provider in (self._raw_ocr_providers if include_ocr and not saved_ocr else ())
        )
        if saved_ocr:
            raw_ocr_tasks = (
                asyncio.create_task(
                    asyncio.sleep(
                        0,
                        result=RawOCRResult(
                            status=OCRProviderStatus.AVAILABLE,
                            observations=saved_ocr,
                        ),
                    )
                ),
            )
        ocr_tasks = tuple(task for task in (legacy_ocr_task, *raw_ocr_tasks) if task is not None)
        try:
            catalog = await self._field_semantic_catalog.prompt_catalog(tenant_id)
            context = replace(
                prompt_context or VisionPromptContext(),
                field_semantic_catalog=catalog,
                budget=self._prompt_context_budget,
            )
            with self._span(
                resolved_trace_id,
                tenant_id,
                TraceStage.VISION,
                "extract_invoice_vision",
                {"document_id": document.document_id, "page_count": len(images)},
            ):
                result = await self._provider.extract(
                    images=images,
                    output_schema=output_schema,
                    prompt_context=context,
                    document_id=document.document_id,
                )
            result = replace(
                result,
                page_quality=page_quality,
                anomalies=(
                    *result.anomalies,
                    *(
                        ExtractionAnomaly(
                            code,
                            (
                                "批次票据区域分辨率低于参考尺寸，仅提示；按字段证据判定"
                                if code == "batch_native_resolution_low"
                                else "批次票据区域清晰度不足，需核对原件"
                            ),
                            None,
                            None,
                        )
                        for code in batch_quality_blockers
                    ),
                ),
            )
            with self._span(
                resolved_trace_id,
                tenant_id,
                TraceStage.FIELD_SEMANTIC_BINDING,
                "bind_observed_field_labels",
                {"document_id": document.document_id},
            ):
                result = await self._bind_field_labels(
                    result,
                    tenant_id,
                    label_matching_budget,
                )
            if vision_baseline_sink is not None:
                vision_baseline_sink(result)
            return await self._add_ocr_evidence(
                result=result,
                images=images,
                output_schema=output_schema,
                prompt_context=context,
                persist_artifacts=persist_artifacts,
                targeted_reread_mode=targeted_reread_mode,
                legacy_ocr_task=legacy_ocr_task,
                raw_ocr_tasks=raw_ocr_tasks,
                source_ocr_task=source_ocr_task,
                tenant_id=tenant_id,
                document_id=document.document_id,
                trace_id=resolved_trace_id,
                label_matching_budget=label_matching_budget,
            )
        except BaseException:
            for task in ocr_tasks:
                task.cancel()
            if source_ocr_task is not None:
                source_ocr_task.cancel()
            await asyncio.gather(*ocr_tasks, return_exceptions=True)
            if source_ocr_task is not None:
                await asyncio.gather(source_ocr_task, return_exceptions=True)
            raise

    async def _observe_batch_source(
        self,
        context: dict[str, Any],
        images: Sequence[VisionImage],
        tenant_id: str,
        child_document_id: str,
    ) -> RawOCRResult:
        try:
            assert self._document_repository is not None
            source = await self._document_repository.get_document(
                context["source_document_id"],
                tenant_id,
            )
            if source is None:
                raise DocumentIntegrityError("Batch source document is unavailable")
            content = await self._file_storage.read(source.storage_uri)
            if not compare_digest(sha256(content).hexdigest(), source.checksum):
                raise DocumentIntegrityError("Batch source checksum does not match")
            inspected = await self._document_processor.inspect(
                UploadDocument(None, source.mime_type, content),
                self._limits,
            )
            source_images = await self._document_processor.to_vision_images(
                content,
                inspected,
                self._limits,
            )
            result = await self._raw_ocr_providers[0].observe_raw(source_images)
            if result.status is not OCRProviderStatus.AVAILABLE:
                return result
            selected: list[RawOCRObservation] = []
            heights: list[float] = []
            excluded = 0
            for observation in result.observations:
                box = observation.bounding_box
                if box is None or observation.page_number > len(source_images):
                    excluded += 1
                    continue
                source_image = source_images[observation.page_number - 1]
                matches = []
                for index, region in enumerate(context["regions"]):
                    if region["page_number"] != observation.page_number:
                        continue
                    bounds = (
                        region["left"] * source_image.width,
                        region["top"] * source_image.height,
                        region["right"] * source_image.width,
                        region["bottom"] * source_image.height,
                    )
                    if not (
                        bounds[0] <= box[0] < box[2] <= bounds[2]
                        and bounds[1] <= box[1] < box[3] <= bounds[3]
                    ):
                        continue
                    matches.append((index, bounds))
                ambiguous = any(
                    other["page_number"] == observation.page_number
                    and other["left"] * source_image.width < box[2]
                    and box[0] < other["right"] * source_image.width
                    and other["top"] * source_image.height < box[3]
                    and box[1] < other["bottom"] * source_image.height
                    for other in context["other_regions"]
                )
                if len(matches) != 1 or ambiguous:
                    excluded += 1
                    continue
                index, bounds = matches[0]
                target = images[index]
                scale_x = target.width / (bounds[2] - bounds[0])
                scale_y = target.height / (bounds[3] - bounds[1])
                selected.append(
                    replace(
                        observation,
                        source_id=f"{observation.source_id}:batch-region:{index + 1}",
                        page_number=index + 1,
                        bounding_box=(
                            (box[0] - bounds[0]) * scale_x,
                            (box[1] - bounds[1]) * scale_y,
                            (box[2] - bounds[0]) * scale_x,
                            (box[3] - bounds[1]) * scale_y,
                        ),
                    )
                )
                heights.append(box[3] - box[1])
            _LOGGER.info(
                "batch_source_ocr_filter",
                extra={
                    "document_id": child_document_id,
                    "included_count": len(selected),
                    "excluded_count": excluded,
                    "median_text_height_px": median(heights) if heights else None,
                },
            )
            return RawOCRResult(status=OCRProviderStatus.AVAILABLE, observations=tuple(selected))
        except Exception as exc:
            _LOGGER.warning(
                "batch_source_ocr_unavailable",
                extra={
                    "document_id": child_document_id,
                    "error_type": type(exc).__name__,
                },
            )
            return RawOCRResult(
                status=OCRProviderStatus.UNAVAILABLE, anomalies=("batch_source_ocr_unavailable",)
            )

    async def _observe_legacy_ocr_traced(
        self,
        images: Sequence[VisionImage],
        output_schema: type[InvoiceT],
        trace_id: str,
        tenant_id: str,
    ) -> tuple[OCRFieldObservation, ...]:
        with self._span(
            trace_id,
            tenant_id,
            TraceStage.OCR,
            "observe_legacy_ocr",
            {"page_count": len(images)},
        ):
            return await self._observe_legacy_ocr(images, output_schema)

    async def _observe_raw_ocr_traced(
        self,
        provider: RawOCRProvider,
        images: Sequence[VisionImage],
        trace_id: str,
        tenant_id: str,
    ) -> RawOCRResult:
        with self._span(
            trace_id,
            tenant_id,
            TraceStage.OCR,
            "observe_raw_ocr",
            {"page_count": len(images)},
        ):
            return await self._observe_raw_ocr(provider, images)

    def _span(
        self,
        trace_id: str,
        tenant_id: str,
        stage: TraceStage,
        operation: str,
        attributes: dict[str, str | int | float | bool | None] | None = None,
    ) -> AbstractContextManager[None]:
        if self._privacy_telemetry is None:
            return nullcontext()
        return self._privacy_telemetry.span(
            trace_id=trace_id,
            tenant_id=tenant_id,
            stage=stage,
            operation=operation,
            attributes=attributes,
        )

    async def _add_ocr_evidence(
        self,
        *,
        result: ExtractionResult[InvoiceT],
        legacy_ocr_task: asyncio.Task[tuple[OCRFieldObservation, ...]] | None,
        raw_ocr_tasks: Sequence[asyncio.Task[RawOCRResult]],
        source_ocr_task: asyncio.Task[RawOCRResult] | None = None,
        tenant_id: str,
        document_id: str,
        trace_id: str | None = None,
        images: Sequence[VisionImage] = (),
        output_schema: type[InvoiceT] | None = None,
        prompt_context: VisionPromptContext | None = None,
        persist_artifacts: bool = True,
        targeted_reread_mode: Literal["off", "shadow", "apply"] | None = None,
        label_matching_budget: FieldLabelMatchingBudget | None = None,
    ) -> ExtractionResult[InvoiceT]:
        """Merge request-local OCR after Vision without changing source authority."""

        legacy_observations = result.ocr_observations
        if legacy_ocr_task is not None:
            legacy_observations = (
                *legacy_observations,
                *await legacy_ocr_task,
            )
        comparison_service = self._ocr_comparison_service
        policy = (
            comparison_service.quality_policy
            if isinstance(comparison_service, DeterministicMultiSourceOCRComparisonService)
            else OCRComparisonPolicy(version="optional-ocr-quality-v1")
        )
        # 旧Provider未提供分数时保持兼容；一旦提供分数必须通过同一质量门槛。
        legacy_observations = tuple(
            item for item in legacy_observations
            if item.provider_score is None or policy.accepts_provider_score(item)
        )
        result = replace(result, ocr_observations=legacy_observations)

        if not raw_ocr_tasks and source_ocr_task is None:
            return result
        raw_results = tuple(await asyncio.gather(*raw_ocr_tasks))
        if source_ocr_task is not None:
            source_result = await source_ocr_task
            if source_result.status is OCRProviderStatus.AVAILABLE:
                raw_results = (*raw_results, source_result)
        if isinstance(comparison_service, DeterministicMultiSourceOCRComparisonService):
            raw_results = tuple(comparison_service.filter_result(item) for item in raw_results)
        else:
            raw_results = tuple(
                replace(item, observations=tuple(
                    observation for observation in item.observations
                    if policy.accepts_provider_score(observation)
                ))
                for item in raw_results
            )
        if persist_artifacts and self._artifact_service is not None:
            try:
                await self._artifact_service.store_ocr(
                    tenant_id,
                    document_id,
                    raw_results,
                    uuid4().hex,
                )
            except Exception as exc:
                _LOGGER.warning(
                    "ocr_artifact_storage_degraded",
                    extra={"error_type": type(exc).__name__},
                )
        facts = self._correction_scope_resolver.current_facts(result.invoice)
        if comparison_service is None:
            return replace(
                result,
                raw_ocr_observations=tuple(
                    observation
                    for raw_result in raw_results
                    for observation in raw_result.observations
                ),
            )
        if facts is None:
            degraded = comparison_service.degrade(
                result=result,
                raw_results=raw_results,
                reason_code="ocr_comparison.document_type_unavailable",
            )
            self._log_comparison_diagnostics(degraded, raw_results, document_id, trace_id)
            return degraded
        try:
            compared = await comparison_service.compare(
                tenant_id=tenant_id,
                document_id=document_id,
                document_type=facts.document_type,
                result=result,
                raw_results=raw_results,
                label_matching_budget=label_matching_budget,
            )
            self._log_comparison_diagnostics(compared, raw_results, document_id, trace_id)
            mode = targeted_reread_mode or self._targeted_reread_mode
            if mode != "off" and output_schema is not None and prompt_context is not None:
                compared = await self._targeted_reread(
                    compared,
                    images,
                    output_schema,
                    prompt_context,
                    tenant_id,
                    document_id,
                    facts.document_type,
                    raw_results,
                    comparison_service,
                    targeted_reread_mode,
                    label_matching_budget=label_matching_budget,
                )
                self._log_comparison_diagnostics(
                    compared,
                    raw_results,
                    document_id,
                    trace_id,
                    phase="after_reread",
                )
            return self._reconcile_current_evidence(compared)
        except Exception as exc:
            if should_abort_evaluation(exc):
                raise
            degraded = comparison_service.degrade(
                result=result,
                raw_results=raw_results,
                reason_code=f"ocr_comparison.{type(exc).__name__.lower()}",
            )
            _LOGGER.warning(
                "ocr_comparison_degraded",
                extra={
                    "document_id": document_id,
                    "trace_id": trace_id,
                    "error_type": type(exc).__name__,
                },
            )
            self._log_comparison_diagnostics(degraded, raw_results, document_id, trace_id)
            return degraded

    @staticmethod
    def _log_comparison_diagnostics(
        result: ExtractionResult[InvoiceT],
        raw_results: Sequence[RawOCRResult],
        document_id: str,
        trace_id: str | None,
        *,
        phase: str = "baseline",
    ) -> None:
        _LOGGER.info(
            "ocr_vision_evidence_summary",
            extra={
                "document_id": document_id,
                "trace_id": trace_id,
                "comparison_phase": phase,
                "ocr_provider_available_count": sum(
                    item.status is OCRProviderStatus.AVAILABLE for item in raw_results
                ),
                "ocr_provider_unavailable_count": sum(
                    item.status is OCRProviderStatus.UNAVAILABLE for item in raw_results
                ),
                "raw_observation_count": sum(len(item.observations) for item in raw_results),
                "bound_field_count": len({item.field_path for item in result.ocr_observations}),
            },
        )
        for comparison in result.ocr_comparisons:
            observations = tuple(
                item
                for item in result.ocr_observations
                if item.field_path == comparison.canonical_field_path
            )
            _LOGGER.info(
                "ocr_vision_field_comparison",
                extra={
                    "document_id": document_id,
                    "trace_id": trace_id,
                    "comparison_phase": phase,
                    "field_path": comparison.canonical_field_path,
                    "outcome": comparison.outcome.value,
                    "vision_candidate_count": len(comparison.vision_candidates),
                    "ocr_candidate_count": len(comparison.ocr_candidates),
                    "ocr_observation_count": len(observations),
                    "ocr_located_count": sum(
                        item.bounding_box is not None for item in observations
                    ),
                    "reason_codes": [
                        code for code in comparison.reason_codes if code in _SAFE_COMPARISON_REASONS
                    ],
                    "review_required": comparison.review_required,
                },
            )

    async def _targeted_reread(
        self,
        result: ExtractionResult[InvoiceT],
        images: Sequence[VisionImage],
        output_schema: type[InvoiceT],
        context: VisionPromptContext,
        tenant_id: str,
        document_id: str,
        document_type: str,
        raw_results: Sequence[RawOCRResult] | None,
        comparison_service: DeterministicMultiSourceOCRComparisonService[InvoiceT],
        mode: Literal["off", "shadow", "apply"] | None = None,
        label_matching_budget: FieldLabelMatchingBudget | None = None,
        attempted_paths: list[str] | None = None,
        max_attempts: int = 3,
        *,
        allow_nonempty_evaluation: bool = False,
    ) -> ExtractionResult[InvoiceT]:
        invoice = result.invoice
        if not isinstance(invoice, BaseModel) or not context.focus_field_paths:
            return result
        invoice_model: BaseModel = invoice
        if mode is None and self._targeted_reread_mode == "apply":
            if not await self._online_reread_gate_passed(tenant_id, context):
                _LOGGER.warning(
                    "targeted_reread_apply_gate_blocked",
                    extra={"tenant_id": tenant_id},
                )
                return result
        conflicting = (
            set(context.reviewed_examples.conflicting_field_paths)
            if context.reviewed_examples is not None
            else set()
        )
        selected: dict[str, OCRFieldObservation | None] = {}
        hints: list[CurrentRegionHint] = []
        for path in context.focus_field_paths:
            if len(selected) >= max_attempts:
                break
            if path in conflicting or path not in type(invoice_model).model_fields:
                continue
            eligibility = current_reread_eligibility(
                result,
                path,
                allow_nonempty=allow_nonempty_evaluation,
            )
            if eligibility == "eligible_label_anchor":
                anchor = current_label_location_anchor(result, path)
                page = next(
                    (
                        item
                        for item in images
                        if anchor is not None and item.page_number == anchor.page_number
                    ),
                    None,
                )
                if anchor is None or anchor.bounding_box is None or page is None:
                    continue
                if anchor.bounding_box[2] > page.width or anchor.bounding_box[3] > page.height:
                    continue
                selected[path] = None
                hints.append(
                    CurrentRegionHint(
                        field_path=path,
                        page_number=page.page_number,
                        label_box=anchor.bounding_box,
                        value_box=None,
                        coordinate_space="attached_page_pixels",
                    )
                )
                continue
            if eligibility != "eligible":
                continue
            observations = [
                item
                for item in result.ocr_observations
                if item.field_path == path and item.binding_status is FieldBindingStatus.ACCEPTED
            ]
            if len(observations) != 1:
                continue
            current_ocr = observations[0]
            if current_ocr.bounding_box is None or current_ocr.page_number is None:
                continue
            page = next(
                (item for item in images if item.page_number == current_ocr.page_number), None
            )
            if page is None:
                continue
            links = tuple(
                item
                for item in result.field_binding_evidence
                if item.binding_decision is not None
                and item.binding_decision.status is FieldBindingStatus.ACCEPTED
                and item.binding_decision.selected_canonical_field_path == path
                and item.current_value_unique
                and item.bounding_box is not None
                and item.current_value_box is not None
                and item.page_number == current_ocr.page_number
            )
            if len(links) != 1:
                continue
            link = links[0]
            if link.bounding_box is None or link.current_value_box is None:
                continue
            field = type(invoice_model).model_fields[path]
            if field.annotation is None:
                continue
            if (
                link.current_value_box[2] > page.width
                or link.current_value_box[3] > page.height
                or link.bounding_box[2] > page.width
                or link.bounding_box[3] > page.height
            ):
                continue
            selected[path] = current_ocr
            hints.append(
                CurrentRegionHint(
                    field_path=path,
                    page_number=page.page_number,
                    label_box=link.bounding_box,
                    value_box=link.current_value_box,
                    coordinate_space="attached_page_pixels",
                )
            )
        if not selected:
            return result
        if attempted_paths is not None:
            attempted_paths.extend(selected)
        field_definitions: dict[str, Any] = {
            path: (
                type(invoice_model).model_fields[path].annotation,
                Field(
                    ...,
                    description=type(invoice_model).model_fields[path].description,
                ),
            )
            for path in selected
        }
        focused_schema = create_model(
            "FocusedInvoiceBatch",
            __config__=ConfigDict(extra="forbid"),
            **field_definitions,
        )
        try:
            focused = await self._provider.extract(
                images=tuple(
                    page
                    for page in images
                    if any(hint.page_number == page.page_number for hint in hints)
                ),
                output_schema=focused_schema,
                prompt_context=VisionPromptContext(
                    focus_field_paths=tuple(selected),
                    current_region_hint=hints[0],
                    current_region_hints=tuple(hints),
                    reviewed_examples=context.reviewed_examples,
                    field_semantic_catalog=(
                        replace(
                            context.field_semantic_catalog,
                            definitions=tuple(
                                item
                                for item in context.field_semantic_catalog.definitions
                                if item.canonical_field_path in selected
                            ),
                        )
                        if context.field_semantic_catalog is not None
                        else None
                    ),
                    budget=context.budget,
                ),
                document_id=document_id,
            )
        except Exception as exc:
            if should_abort_evaluation(exc):
                raise
            _LOGGER.warning(
                "targeted_batch_reread_degraded",
                extra={
                    "field_count": len(selected),
                    "error_type": type(exc).__name__,
                },
            )
            return result
        for path, ocr in selected.items():
            try:
                value = getattr(focused.invoice, path) if focused.invoice is not None else None
                evidence = next(
                    (item for item in focused.field_evidence if item.field_path == path),
                    None,
                )
                if value is None or evidence is None:
                    _LOGGER.info(
                        "targeted_reread_not_applied",
                        extra={
                            "resource_type": "invoice_field",
                            "resource_id": path,
                            "error_code": "focused_evidence_missing",
                        },
                    )
                    continue
                if ocr is None:
                    if (
                        evidence.source is not EvidenceSource.VISUAL
                        or evidence.readability is not Readability.READABLE
                        or evidence.ambiguous
                        or evidence.page_number
                        != next(hint.page_number for hint in hints if hint.field_path == path)
                    ):
                        continue
                    candidates = evidence.candidate_values
                    if not candidates:
                        continue
                    result = replace(
                        result,
                        field_evidence=tuple(
                            replace(
                                item,
                                candidate_values=candidates,
                                page_number=evidence.page_number,
                                ambiguous=True,
                                validation_signals=(
                                    *item.validation_signals,
                                    "label_anchor_location_unverified",
                                ),
                            )
                            if item.field_path == path
                            else item
                            for item in result.field_evidence
                        ),
                    )
                    self._record_reread_decision(document_id, path, "review_required")
                    continue
                if not self._reread_agrees(path, value, evidence, ocr, type(invoice_model)):
                    _LOGGER.info(
                        "targeted_reread_not_applied",
                        extra={
                            "resource_type": "invoice_field",
                            "resource_id": path,
                            "error_code": "current_sources_disagree",
                        },
                    )
                    continue
                _LOGGER.info("targeted_reread_corrob", extra={"field_path": path})
                if (mode or self._targeted_reread_mode) == "shadow":
                    self._record_reread_decision(document_id, path, "shadow")
                    continue
                payload = invoice_model.model_dump(mode="python")
                payload[path] = value
                amended = replace(
                    result,
                    invoice=cast(InvoiceT, type(invoice_model).model_validate(payload)),
                    field_evidence=tuple(
                        replace(
                            item,
                            candidate_values=evidence.candidate_values,
                            page_number=evidence.page_number,
                            readability=evidence.readability,
                            ambiguous=False,
                            validation_signals=(
                                *evidence.validation_signals,
                                "targeted_region_reread",
                            ),
                        )
                        if item.field_path == path
                        else item
                        for item in result.field_evidence
                    ),
                )
                verified = (
                    await comparison_service.compare(
                        tenant_id=tenant_id,
                        document_id=document_id,
                        document_type=document_type,
                        result=amended,
                        raw_results=raw_results,
                        label_matching_budget=label_matching_budget,
                    )
                    if raw_results is not None
                    else await comparison_service.compare_bound(
                        tenant_id=tenant_id,
                        document_type=document_type,
                        result=amended,
                        field_path=path,
                    )
                )
                reread_comparison = next(
                    (
                        item
                        for item in verified.ocr_comparisons
                        if item.canonical_field_path == path
                    ),
                    None,
                )
                if (
                    reread_comparison is None
                    or reread_comparison.outcome is not OCRComparisonOutcome.CORROBORATED
                    or reread_comparison.review_required
                    or reread_comparison.conflicting_sources
                ):
                    _LOGGER.info(
                        "targeted_reread_not_applied",
                        extra={
                            "resource_type": "invoice_field",
                            "resource_id": path,
                            "error_code": "ocr_not_corroborated",
                        },
                    )
                    self._record_reread_decision(document_id, path, "review_required")
                    continue
                self._record_reread_decision(document_id, path, "accepted")
                result = verified
                if not isinstance(verified.invoice, BaseModel):
                    break
                invoice_model = verified.invoice
            except Exception as exc:
                if should_abort_evaluation(exc):
                    raise
                _LOGGER.warning(
                    "targeted_reread_degraded",
                    extra={"field_path": path, "error_type": type(exc).__name__},
                )
                continue
        return result

    async def reread_baseline(
        self,
        document: DocumentReference,
        baseline: ExtractionResult[InvoiceT],
        output_schema: type[InvoiceT],
        tenant_id: str,
        context: VisionPromptContext,
        *,
        max_attempts: int = 3,
    ) -> tuple[ExtractionResult[InvoiceT], tuple[str, ...]]:
        """Read only current-image regions, retaining the paired OCR baseline."""
        from invoice_intelligence.application.services.field_patterns import (
            attach_pattern_references,
        )

        baseline = attach_pattern_references(baseline, context.reviewed_examples)
        if max_attempts < 0 or max_attempts > 3:
            raise ValueError("Evaluation reread budget is outside the supported range")
        if not context.focus_field_paths or max_attempts == 0:
            return baseline, ()
        content = await self._file_storage.read(document.storage_uri)
        if not compare_digest(sha256(content).hexdigest(), document.checksum):
            raise DocumentIntegrityError("Stored document checksum changed during reread")
        inspected = await self._document_processor.inspect(
            UploadDocument(filename=None, declared_mime_type=document.mime_type, content=content),
            self._limits,
        )
        images = await self._document_processor.to_vision_images(
            content=content,
            inspected=inspected,
            limits=self._limits,
        )
        facts = self._correction_scope_resolver.current_facts(baseline.invoice)
        if facts is None or self._ocr_comparison_service is None:
            return baseline, ()
        attempted: list[str] = []
        updated = await self._targeted_reread(
            baseline,
            images,
            output_schema,
            context,
            tenant_id,
            document.document_id,
            facts.document_type,
            None,
            self._ocr_comparison_service,
            "apply",
            None,
            attempted,
            max_attempts,
            allow_nonempty_evaluation=True,
        )
        return self._reconcile_current_evidence(updated), tuple(attempted)

    async def refine_baseline(
        self,
        document: DocumentReference,
        baseline: ExtractionResult[InvoiceT],
        output_schema: type[InvoiceT],
        tenant_id: str,
        context: VisionPromptContext,
        *,
        current_run_id: str | None = None,
    ) -> ExtractionResult[InvoiceT]:
        """复用首轮结果，仅在现有上线门禁允许时批量核对当前区域。"""
        from invoice_intelligence.application.services.field_patterns import (
            attach_pattern_references,
        )

        if isinstance(baseline, ExtractionResult):
            baseline = attach_pattern_references(baseline, context.reviewed_examples)
        mode = getattr(self, "_pattern_mode", None) or self._targeted_reread_mode
        fixed = current_isolated_binding(tenant_id)
        if fixed is not None and fixed.get("purpose") == "accuracy_validation":
            # 隔离验收只有显式列入验证白名单时才允许证明实际模式应用。
            # 其他验收租户继续保持 shadow，避免把验证配置当成正式发布。
            mode = (
                "apply"
                if tenant_id in getattr(self, "_pattern_validation_tenants", ())
                else "shadow"
            )
        controlled_mode = getattr(self, "_controlled_text_review_mode", "off")
        if not context.focus_field_paths and controlled_mode == "off":
            note_text_review("no_focus_controlled_off")
            return baseline
        validator = getattr(self, "_validate_baseline", None)
        if controlled_mode != "off" and (
            baseline.invoice is None or validator is not None and validator(baseline).rejected
        ):
            note_text_review("baseline_ineligible")
            return baseline
        if mode == "off" and getattr(self, "_pattern_matching_service", None) is None:
            note_text_review("matcher_unavailable")
            return baseline
        facts = self._correction_scope_resolver.current_facts(baseline.invoice)
        if facts is None or self._ocr_comparison_service is None:
            note_text_review("missing_review_inputs")
            return baseline
        catalog = await self._field_semantic_catalog.prompt_catalog(tenant_id)
        context = replace(context, field_semantic_catalog=catalog)
        if mode == "apply" and not await self._pattern_apply_gate_passed(tenant_id, context):
            mode = "shadow"
        if self._pattern_matching_service is not None:
            matching_context = context.reviewed_examples
            targets = context.focus_field_paths
            if fixed is not None and fixed.get("purpose") == "accuracy_validation":
                targets = tuple(str(fixed.get("validation_targets", "")).split(","))
            matching_context = (
                replace(
                    matching_context,
                    verified_correct_examples=tuple(
                        e
                        for e in matching_context.verified_correct_examples
                        if e.field_path in targets
                    ),
                    reviewed_correction_examples=tuple(
                        e
                        for e in matching_context.reviewed_correction_examples
                        if e.field_path in targets
                    ),
                    reviewed_negative_examples=tuple(
                        e
                        for e in matching_context.reviewed_negative_examples
                        if e.field_path in targets
                    ),
                )
                if matching_context is not None and mode != "off"
                else None
            )
            try:
                saved_suggestion = None
                if (
                    getattr(self, "_controlled_text_review_mode", "off") == "off"
                    and getattr(self, "_run_evidence", None) is not None
                    and current_run_id is not None
                ):
                    saved_suggestion = await self._run_evidence.load_suggestion(
                        tenant_id,
                        document.document_id,
                        current_run_id,
                    )
                if saved_suggestion is not None:
                    proposed = cast(
                        ExtractionResult[InvoiceT],
                        self._run_evidence.restore_suggestion(
                            saved_suggestion,
                            output_schema,
                        ),
                    )
                else:

                    async def match() -> ExtractionResult[InvoiceT]:
                        return await self.match_baseline_patterns(
                            document,
                            baseline,
                            tenant_id,
                            matching_context,
                            current_run_id=current_run_id,
                            review_paths=context.focus_field_paths,
                        )

                    controlled = getattr(self, "_controlled_text_review", None)
                    review_mode = getattr(self, "_controlled_text_review_mode", "off")
                    if controlled is not None and review_mode != "off" and current_run_id:
                        proposed = await controlled.execute(
                            tenant_id=tenant_id,
                            run_id=current_run_id,
                            document_id=document.document_id,
                            checksum=document.checksum,
                            baseline=baseline,
                            output_schema=output_schema,
                            policy_snapshot={
                                "mode": review_mode,
                                "binding": fixed,
                                "pattern_mode": mode,
                                "targets": context.focus_field_paths,
                                "matching": self._pattern_matching_service.policy_identity,
                                "memory": repr(matching_context),
                            },
                            execute=match,
                        )
                    else:
                        proposed = await match()
                from invoice_intelligence.application.services.execution_optimization import (
                    optimization_enabled,
                )

                if (
                    optimization_enabled(tenant_id)
                    and mode == "apply"
                    and not await self._pattern_apply_gate_passed(tenant_id, context)
                ):
                    raise ResourceConflictError("Memory publication changed before application")
                if getattr(self, "_run_evidence", None) is not None and current_run_id is not None:
                    await self._run_evidence.save_suggestion(
                        tenant_id,
                        document.document_id,
                        current_run_id,
                        proposed,
                    )
            except Exception as exc:
                # 可选增强失败不能丢弃成功基线，也不进入另一次识别或重读。
                if fixed is not None and fixed.get("purpose") == "accuracy_validation":
                    raise
                frame = exc.__traceback__
                while frame is not None and frame.tb_next is not None:
                    frame = frame.tb_next
                _LOGGER.warning(
                    "field_pattern_online_matching_failed",
                    extra={
                        "document_id": document.document_id,
                        "error_type": type(exc).__name__,
                        "stage": "field_pattern_matching",
                        "error_source_function": frame.tb_frame.f_code.co_name if frame else None,
                        "error_source_line": frame.tb_lineno if frame else None,
                    },
                )
                return replace(
                    baseline,
                    anomalies=(
                        *baseline.anomalies,
                        *(
                            ExtractionAnomaly(
                                code=(
                                    "field_pattern.shadow_matching_unavailable"
                                    if mode == "shadow"
                                    else "field_pattern.matching_unavailable"
                                ),
                                message=(
                                    "shadow语义模式增强失败，业务结果沿用当前基线证据"
                                    if mode == "shadow"
                                    else "语义模式增强失败，保留当前证据并转人工审核"
                                ),
                                field_path=None if mode == "shadow" else path,
                                page_number=None,
                            )
                            for path in context.focus_field_paths
                        ),
                    ),
                )
            if getattr(self, "_controlled_text_review_mode", "off") == "shadow":
                return proposed
            if mode == "shadow":
                from invoice_intelligence.application.services.current_evidence_review import (
                    apply_review_choices,
                    review_candidates,
                )

                baseline = await apply_review_choices(
                    self._ocr_comparison_service,
                    tenant_id,
                    replace(baseline, current_evidence_reviews=proposed.current_evidence_reviews),
                    review_candidates(baseline, context.focus_field_paths),
                )
                by_id = {item.evidence_id: item for item in proposed.field_binding_evidence}
                return replace(
                    baseline,
                    field_binding_evidence=tuple(
                        replace(
                            link,
                            pattern_matches=tuple(
                                replace(
                                    match,
                                    reason_codes=tuple(
                                        dict.fromkeys(
                                            (
                                                *match.reason_codes,
                                                "field_pattern.shadow_suggestion",
                                            )
                                        )
                                    ),
                                )
                                for match in by_id[link.evidence_id].pattern_matches
                            ),
                            pattern_references=by_id[link.evidence_id].pattern_references,
                        )
                        if link.evidence_id in by_id
                        else link
                        for link in baseline.field_binding_evidence
                    ),
                )
            return proposed
        if fixed is not None and fixed.get("validation_recovery") is not None:
            raise ResourceConflictError("Validation recovery requires pattern matching")
        if mode == "off":
            return baseline
        if self._targeted_reread_mode == "off":
            return baseline
        if self._targeted_reread_mode == "apply" and not await self._online_reread_gate_passed(
            tenant_id,
            context,
        ):
            return baseline
        content = await self._file_storage.read(document.storage_uri)
        if not compare_digest(sha256(content).hexdigest(), document.checksum):
            raise DocumentIntegrityError("Stored document checksum changed during reread")
        inspected = await self._document_processor.inspect(
            UploadDocument(filename=None, declared_mime_type=document.mime_type, content=content),
            self._limits,
        )
        images = await self._document_processor.to_vision_images(
            content=content,
            inspected=inspected,
            limits=self._limits,
        )
        updated = await self._targeted_reread(
            baseline,
            images,
            output_schema,
            context,
            tenant_id,
            document.document_id,
            facts.document_type,
            None,
            self._ocr_comparison_service,
            mode,
        )
        return self._reconcile_current_evidence(updated)

    async def match_baseline_patterns(
        self,
        document: DocumentReference,
        baseline: ExtractionResult[InvoiceT],
        tenant_id: str,
        reviewed_examples: ReviewedExamplePromptContext | None,
        *,
        excluded_document_ids: tuple[str, ...] = (),
        excluded_checksums: tuple[str, ...] = (),
        current_run_id: str | None = None,
        review_paths: tuple[str, ...] = (),
    ) -> ExtractionResult[InvoiceT]:
        """提取与隔离评估共享同一匹配服务，不执行局部重读。"""
        from invoice_intelligence.application.services.field_patterns import (
            attach_pattern_references,
        )

        result = attach_pattern_references(
            baseline,
            reviewed_examples,
            current_run_id=current_run_id,
        )
        if self._pattern_matching_service is None:
            return result
        from invoice_intelligence.application.services.current_evidence_review import (
            apply_review_choices,
            review_candidates,
        )

        controlled_mode = getattr(self, "_controlled_text_review_mode", "off")
        validator = getattr(self, "_validate_baseline", None)
        gate = validator(result) if validator is not None else None
        if controlled_mode != "off" and (
            result.invoice is None or gate is not None and gate.rejected
        ):
            return result
        current_candidates = review_candidates(result, review_paths)
        if controlled_mode != "off":
            from invoice_intelligence.domain.value_normalization import (
                NORMALIZATION_VERSION,
                comparable_value,
                field_kind,
            )

            blocked_paths = {
                candidate.field_path for candidate in current_candidates if candidate.role_conflicts
            }
            current_candidates = tuple(
                replace(
                    candidate,
                    normalization_version=NORMALIZATION_VERSION,
                    comparison_value=(
                        str(value)
                        if (
                            value := comparable_value(
                                candidate.current_value,
                                field_kind(candidate.field_path),
                            )
                        )
                        is not None
                        else None
                    ),
                )
                for candidate in current_candidates
                if candidate.field_path not in blocked_paths
                and candidate.current_value.strip().casefold()
                not in {
                    "",
                    "null",
                    "none",
                    "未识别",
                    "未提供",
                }
            )
        definitions = (
            await self._field_semantic_catalog.prompt_catalog(tenant_id)
            if (review_paths or controlled_mode != "off")
            else None
        )
        schema_fields = (
            tuple(
                {
                    "field_path": d.canonical_field_path,
                    "display_name": d.display_name,
                    "description": d.description,
                    "value_type": d.value_type,
                }
                for d in definitions.definitions
                if controlled_mode != "off" or d.canonical_field_path in review_paths
            )
            if definitions is not None
            else ()
        )
        from invoice_intelligence.application.ports.current_evidence_review import (
            ReviewFieldSummary,
        )

        summary: tuple[ReviewFieldSummary, ...] = ()
        full_evidence = None
        if controlled_mode != "off":
            from invoice_intelligence.application.services.text_review_batch import (
                build_field_summary,
            )

            summary = build_field_summary(result, schema_fields, current_candidates, gate)
            mutable = {s.field_path for s in summary if not s.readonly and not s.truncated}
            current_candidates = tuple(c for c in current_candidates if c.field_path in mutable)
            from invoice_intelligence.application.ports.current_evidence_review import (
                build_full_evidence_package,
            )

            full_evidence = build_full_evidence_package(
                result,
                summary,
                current_candidates,
                schema_fields,
            )
        matched = await self._pattern_matching_service.apply(
            tenant_id=tenant_id,
            document=document,
            baseline=result,
            context=reviewed_examples,
            excluded_document_ids=excluded_document_ids,
            excluded_checksums=excluded_checksums,
            current_run_id=current_run_id,
            review_candidates=current_candidates,
            schema_fields=schema_fields,
            **({"field_summary": summary} if controlled_mode != "off" else {}),
            **({"full_evidence": full_evidence} if full_evidence is not None else {}),
        )
        if controlled_mode != "off":
            from invoice_intelligence.domain.value_normalization import NORMALIZATION_VERSION

            matched = replace(
                matched,
                current_evidence_reviews=tuple(
                    replace(
                        review,
                        normalization_version=NORMALIZATION_VERSION,
                        trigger_reason="field_summary_review",
                    )
                    for review in matched.current_evidence_reviews
                ),
            )
        if controlled_mode == "shadow":
            return replace(
                result,
                current_evidence_reviews=tuple(
                    replace(
                        review,
                        applied=False,
                        application_reason="shadow_only",
                    )
                    for review in matched.current_evidence_reviews
                ),
            )
        if self._ocr_comparison_service is None:
            return matched
        if current_candidates:
            matched = await apply_review_choices(
                self._ocr_comparison_service,
                tenant_id,
                matched,
                current_candidates,
            )
        document_types = {
            item.binding_decision.document_type
            for item in matched.field_binding_evidence
            if item.binding_decision is not None
        }
        if len(document_types) != 1:
            return matched
        requalified = await self._ocr_comparison_service.requalify_patterns(
            tenant_id=tenant_id,
            document_type=next(iter(document_types)),
            result=matched,
        )
        protected_paths = {
            r.field_path
            for r in matched.current_evidence_reviews
            if r.version in {"current-evidence-review-v3", "current-evidence-review-v4"}
            and r.applied
        }
        original_comparisons = {c.canonical_field_path: c for c in matched.ocr_comparisons}
        return replace(
            requalified,
            ocr_comparisons=tuple(
                original_comparisons[c.canonical_field_path]
                if c.canonical_field_path in protected_paths
                else c
                for c in requalified.ocr_comparisons
            ),
        )

    @property
    def has_pattern_matching(self) -> bool:
        return self._pattern_matching_service is not None

    @property
    def has_controlled_text_review(self) -> bool:
        return (
            getattr(self, "_controlled_text_review_mode", "off") != "off"
            and self._pattern_matching_service is not None
            and getattr(self, "_controlled_text_review", None) is not None
        )

    def _record_reread_decision(
        self,
        document_id: str,
        field_path: str,
        outcome: str,
    ) -> None:
        if self._model_calls is not None:
            self._model_calls.record_decision(
                operation="targeted_reread",
                identity_key=f"{document_id}:{field_path}",
                outcome=outcome,
                candidate_count=1,
                field_path=field_path,
            )

    async def _pattern_apply_gate_passed(
        self,
        tenant_id: str,
        context: VisionPromptContext,
    ) -> bool:
        if tenant_id in getattr(self, "_pattern_validation_tenants", ()):
            return True
        objects = getattr(self, "_pattern_release_objects", {})
        reader = getattr(self, "_release_reader", None)
        reference = (
            await reader.resolve_release(tenant_id)
            if reader is not None
            else objects.get(tenant_id)
        )
        if reference is None or self._artifact_service is None:
            return False
        accuracy = getattr(self, "_accuracy_publication", None)
        if accuracy is not None:
            try:
                object_id, checksum = reference
                record = await accuracy.require_record(
                    tenant_id,
                    {"object_id": object_id, "checksum": checksum},
                    "memory",
                    require_active=True,
                    allow_released_model_migration=True,
                )
                return record["binding"].get("index_version") is not None
            except Exception:
                return False
        if context.field_semantic_catalog is None or self._example_index_repository is None:
            return False
        try:
            payload = await self._artifact_service.load_pattern_acceptance(
                tenant_id,
                *reference,
            )
            active = await self._example_index_repository.get_active_version(tenant_id)
        except Exception:
            return False
        return bool(
            payload
            and payload.get("tenant_id") == tenant_id
            and payload.get("policy_version") == "current-evidence-alias-support-v1"
            and payload.get("schema_version") == self._schema_version
            and payload.get("model_version") == self._runtime_model_version
            and payload.get("prompt_version") == self._runtime_prompt_version
            and payload.get("catalog_version")
            == context.field_semantic_catalog.catalog_version.value
            and active is not None
            and payload.get("index_version") == active.value
            and payload.get("passed") is True
            and type(payload.get("eligible_fields")) is int
            and cast(int, payload["eligible_fields"]) > 0
            and payload.get("incorrect_auto_passes") == 0
            and payload.get("all_eligible_reused") is True
        )

    async def _online_reread_gate_passed(
        self,
        tenant_id: str,
        context: VisionPromptContext,
    ) -> bool:
        if self._benefit_repository is None or self._example_index_repository is None:
            return False
        if context.field_semantic_catalog is None:
            return False
        try:
            evidence = await self._benefit_repository.latest_run(tenant_id)
            active_index = await self._example_index_repository.get_active_version(tenant_id)
        except Exception:
            return False
        return bool(
            evidence is not None
            and evidence.status == "completed"
            and evidence.completed_at is not None
            and timedelta(0) <= datetime.now(UTC) - evidence.completed_at <= timedelta(days=90)
            and evidence.metrics.get("coverage_sufficient") is True
            and evidence.metrics.get("group_coverage_sufficient") is True
            and evidence.metrics.get("passed") is True
            and not evidence.blocker_codes
            and evidence.case_count >= MIN_PAIRED_CASES
            and evidence.template_group_count >= MIN_TEMPLATE_GROUPS
            and evidence.schema_version == self._schema_version
            and evidence.model_version == self._runtime_model_version
            and evidence.prompt_version == self._runtime_prompt_version
            and evidence.catalog_version == context.field_semantic_catalog.catalog_version.value
            and active_index is not None
            and evidence.index_version == active_index.value
        )

    @staticmethod
    def _crop_ocr_region(
        page: VisionImage,
        box: tuple[float, float, float, float],
        *,
        label_box: tuple[int, int, int, int] | None = None,
    ) -> VisionImage:
        bounds = VisionExtractionService._ocr_crop_bounds(page, box, label_box=label_box)
        with Image.open(BytesIO(page.content)) as image:
            if image.size != (page.width, page.height):
                raise ValueError("OCR region image dimensions do not match")
            region = image.crop(bounds)
            with BytesIO() as output:
                region.save(output, format="PNG")
                return VisionImage(
                    content=output.getvalue(),
                    mime_type="image/png",
                    page_number=page.page_number,
                    width=region.width,
                    height=region.height,
                )

    @staticmethod
    def _ocr_crop_bounds(
        page: VisionImage,
        box: tuple[float, float, float, float],
        *,
        label_box: tuple[int, int, int, int] | None = None,
    ) -> tuple[int, int, int, int]:
        left, top, right, bottom = box
        if right <= left or bottom <= top:
            raise ValueError("OCR region has no area")
        if label_box is not None:
            left = min(left, label_box[0])
            top = min(top, label_box[1])
            right = max(right, label_box[2])
            bottom = max(bottom, label_box[3])
        if left < 0 or top < 0 or right > page.width or bottom > page.height:
            raise ValueError("OCR region is outside the current page")
        margin = max(32, min(128, int(max(right - left, bottom - top))))
        bounds = (
            max(0, int(left) - margin),
            max(0, int(top) - margin),
            min(page.width, int(right) + margin),
            min(page.height, int(bottom) + margin),
        )
        if bounds[2] - bounds[0] < 32 or bounds[3] - bounds[1] < 32:
            raise ValueError("OCR region is outside the current page")
        if (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]) > page.width * page.height * 0.5:
            raise ValueError("OCR region is not sufficiently localized")
        return bounds

    @staticmethod
    def _reread_agrees(
        path: str,
        value: object,
        evidence: object,
        ocr: OCRFieldObservation,
        invoice_type: type[BaseModel],
    ) -> bool:
        if (
            not isinstance(evidence, FieldEvidence)
            or evidence.source is not EvidenceSource.VISUAL
            or evidence.readability is not Readability.READABLE
            or evidence.ambiguous
            or evidence.page_number != ocr.page_number
            or len(evidence.candidate_values) != 1
        ):
            return False
        adapter: TypeAdapter[object] = TypeAdapter(invoice_type.model_fields[path].annotation)
        try:
            visual = adapter.validate_python(evidence.candidate_values[0])
            observed = adapter.validate_python(ocr.candidate_values[0])
        except (TypeError, ValueError, ValidationError):
            return False
        if visual != value:
            return False
        if isinstance(value, str):
            return (
                normalize_ocr_text(value).casefold() == normalize_ocr_text(str(observed)).casefold()
            )
        return observed == value

    @staticmethod
    def _reconcile_current_evidence(
        result: ExtractionResult[InvoiceT],
    ) -> ExtractionResult[InvoiceT]:
        invoice = result.invoice
        if not isinstance(invoice, BaseModel):
            return result
        comparisons = {item.canonical_field_path: item for item in result.ocr_comparisons}
        observations: dict[str, list[OCRFieldObservation]] = {}
        for item in result.ocr_observations:
            if item.binding_status is FieldBindingStatus.ACCEPTED:
                observations.setdefault(item.field_path, []).append(item)
        updates: dict[str, object] = {}
        reconciled_paths: set[str] = set()
        for evidence in result.field_evidence:
            path = evidence.field_path
            if (
                path not in type(invoice).model_fields
                or getattr(invoice, path) is not None
                or evidence.source is not EvidenceSource.VISUAL
                or evidence.readability is not Readability.READABLE
                or evidence.ambiguous
                or evidence.page_number is None
                or len(evidence.candidate_values) != 1
            ):
                continue
            candidate = evidence.candidate_values[0].strip()
            if not candidate or candidate.casefold() in {"null", "none", "n/a"}:
                continue
            comparison = comparisons.get(path)
            if (
                comparison is None
                or comparison.outcome is not OCRComparisonOutcome.CORROBORATED
                or comparison.review_required
                or comparison.conflicting_sources
                or len(comparison.vision_candidates) != 1
                or len(comparison.ocr_candidates) != 1
                or "ocr_comparison.provider_partial_unavailable" in comparison.reason_codes
            ):
                continue
            bound = observations.get(path, [])
            if len(bound) != 1:
                continue
            ocr = bound[0]
            if (
                ocr.binding_status is not FieldBindingStatus.ACCEPTED
                or ocr.page_number != evidence.page_number
                or ocr.bounding_box is None
                or len(ocr.candidate_values) != 1
                or ocr.anomalies
            ):
                continue
            adapter: TypeAdapter[object] = TypeAdapter(type(invoice).model_fields[path].annotation)
            try:
                value = adapter.validate_python(candidate)
                ocr_value = adapter.validate_python(ocr.candidate_values[0])
            except (TypeError, ValueError, ValidationError):
                continue
            if value is None or ocr_value is None:
                continue
            if isinstance(value, str):
                if (
                    normalize_ocr_text(value).casefold()
                    != normalize_ocr_text(str(ocr_value)).casefold()
                ):
                    continue
            elif value != ocr_value:
                continue
            updates[path] = value
            reconciled_paths.add(path)
        if not updates:
            return result
        try:
            payload = invoice.model_dump(mode="python")
            payload.update(updates)
            corrected = type(invoice).model_validate(payload)
        except ValidationError:
            return result
        return replace(
            result,
            invoice=cast(InvoiceT, corrected),
            field_evidence=tuple(
                replace(
                    item,
                    validation_signals=(*item.validation_signals, "dual_source_reconciled"),
                )
                if item.field_path in reconciled_paths
                else item
                for item in result.field_evidence
            ),
        )

    async def _observe_legacy_ocr(
        self,
        images: Sequence[VisionImage],
        output_schema: type[InvoiceT],
    ) -> tuple[OCRFieldObservation, ...]:
        provider = self._ocr_provider
        if provider is None:
            return ()
        try:
            return await provider.observe(images, output_schema)
        except Exception:
            return ()

    async def _observe_raw_ocr(
        self,
        provider: RawOCRProvider,
        images: Sequence[VisionImage],
    ) -> RawOCRResult:
        try:
            return await provider.observe_raw(images)
        except Exception as exc:
            return RawOCRResult(
                status=OCRProviderStatus.UNAVAILABLE,
                anomalies=(f"ocr_{type(exc).__name__.lower()}",),
            )

    async def _bind_field_labels(
        self,
        result: ExtractionResult[InvoiceT],
        tenant_id: str,
        label_matching_budget: FieldLabelMatchingBudget | None = None,
    ) -> ExtractionResult[InvoiceT]:
        binding_service = self._field_semantic_binding_service
        if binding_service is None or not result.field_binding_evidence:
            return result
        facts = self._correction_scope_resolver.current_facts(result.invoice)
        if facts is None:
            return result

        bound: list[FieldBindingEvidence] = []
        anomalies = list(result.anomalies)
        runtime_field_paths = tuple(sorted(facts.field_values))
        date_definitions: Sequence[FieldSemanticDefinition] = ()
        if any(
            self._visual_date_type_requires_parsing(item) for item in result.field_binding_evidence
        ):
            try:
                date_definitions = await self._field_semantic_catalog.list_definitions(
                    tenant_id,
                    document_type=facts.document_type,
                )
            except Exception as exc:
                if should_abort_evaluation(exc):
                    raise
                _LOGGER.warning(
                    "visual_date_type_catalog_unavailable",
                    extra={"tenant_id": tenant_id, "error_type": type(exc).__name__},
                )
        for evidence in result.field_binding_evidence:
            evidence = self._normalize_visual_date_type(result, evidence, date_definitions)
            try:
                decision = await binding_service.bind(
                    FieldSemanticBindingRequest(
                        tenant_id=tenant_id,
                        document_type=facts.document_type,
                        schema_version=self._schema_version,
                        label_matching_budget=label_matching_budget,
                        evidence=replace(
                            evidence,
                            candidate_field_paths=runtime_field_paths,
                        ),
                    )
                )
                bound.append(
                    replace(
                        evidence,
                        candidate_field_paths=tuple(
                            item.canonical_field_path for item in decision.candidates
                        ),
                        binding_decision=decision.to_summary(),
                    )
                )
            except Exception as exc:
                if should_abort_evaluation(exc):
                    raise
                _LOGGER.warning(
                    "field_semantic_binding_failed",
                    extra={
                        "tenant_id": tenant_id,
                        "document_id": evidence.document_id,
                        "evidence_id": evidence.evidence_id,
                        "error_type": type(exc).__name__,
                    },
                )
                bound.append(evidence)
                anomalies.append(
                    ExtractionAnomaly(
                        code="field_binding_unavailable",
                        message="字段语义绑定暂不可用，必须人工确认字段映射。",
                        field_path=None,
                        page_number=evidence.page_number,
                    )
                )
        return replace(
            result,
            field_binding_evidence=tuple(bound),
            anomalies=tuple(anomalies),
        )

    @staticmethod
    def _visual_date_type_requires_parsing(evidence: FieldBindingEvidence) -> bool:
        observed = FieldSemanticBindingService._observed_types(evidence.observed_value_type)
        return not observed or bool(observed & {"format:date", "format:date-time"})

    @staticmethod
    def _normalize_visual_date_type(
        result: ExtractionResult[InvoiceT],
        evidence: FieldBindingEvidence,
        definitions: Sequence[FieldSemanticDefinition],
    ) -> FieldBindingEvidence:
        if not VisionExtractionService._visual_date_type_requires_parsing(evidence):
            return evidence
        paths = DeterministicMultiSourceOCRComparisonService._explicit_label_paths(
            evidence.observed_label,
            {item.canonical_field_path: item for item in definitions},
        )
        if len(paths) != 1 or paths[0] not in {"bookkeeping_datetime", "invoice_date"}:
            return evidence
        observations = tuple(
            item
            for item in result.field_evidence
            if item.field_path == paths[0]
            and item.page_number == evidence.page_number
            and item.source is EvidenceSource.VISUAL
        )
        if (
            len(observations) != 1
            or observations[0].readability is not Readability.READABLE
            or observations[0].ambiguous
            or len(observations[0].candidate_values) != 1
        ):
            return evidence
        observed_type = DeterministicMultiSourceOCRComparisonService._infer_observed_type(
            observations[0].candidate_values[0],
            paths,
            definitions,
        )
        # 未识别的模型类型描述也须由当前候选解析证明，不依赖描述词猜测类型。
        return replace(evidence, observed_value_type=observed_type) if observed_type else evidence
