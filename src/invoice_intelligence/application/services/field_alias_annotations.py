"""Current-document label annotation and advisory suggestion application service."""

import json
import re
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest

from invoice_intelligence.application.errors import (
    BadRequestError,
    ForbiddenError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from invoice_intelligence.application.ports.business_persistence import BusinessQueryRepository
from invoice_intelligence.application.ports.document_processor import DocumentProcessor
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.field_alias_annotations import (
    FieldAliasAnnotationRepository,
)
from invoice_intelligence.application.ports.field_semantics import (
    FieldAliasCandidateRepository,
    FieldAliasRepository,
)
from invoice_intelligence.application.ports.file_storage import FileStorage
from invoice_intelligence.application.ports.validation import RawOCRProvider
from invoice_intelligence.application.services.field_alias_learning import FieldAliasLearningService
from invoice_intelligence.application.services.field_semantic_catalog import FieldSemanticCatalog
from invoice_intelligence.application.services.field_semantic_index_projection import (
    FieldSemanticIndexProjectionService,
)
from invoice_intelligence.application.services.model_observability import ModelCallRecorder
from invoice_intelligence.application.services.vision_extraction import VisionExtractionService
from invoice_intelligence.domain.document import DocumentProcessingLimits, UploadDocument
from invoice_intelligence.domain.extraction import OCRProviderStatus
from invoice_intelligence.domain.field_semantics import (
    FieldAliasStatus,
    FieldBindingEvidence,
    normalize_field_label,
)
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction

_SENSITIVE_LABEL = re.compile(r"@|(?<!\d)\d{7,}(?!\d)|\r|\n")


class FieldAliasAnnotationService:
    def __init__(
        self,
        *,
        repository: FieldAliasAnnotationRepository,
        business_repository: BusinessQueryRepository,
        document_repository: DocumentReferenceRepository,
        storage: FileStorage,
        processor: DocumentProcessor,
        limits: DocumentProcessingLimits,
        catalog: FieldSemanticCatalog[InvoiceExtraction],
        learning: FieldAliasLearningService[InvoiceExtraction],
        candidates: FieldAliasCandidateRepository,
        aliases: FieldAliasRepository,
        schema_version: str,
        raw_ocr: RawOCRProvider | None,
        vision: VisionExtractionService[InvoiceExtraction] | None,
        model_version: str,
        projection: FieldSemanticIndexProjectionService[InvoiceExtraction] | None,
        model_call_recorder: ModelCallRecorder | None = None,
    ) -> None:
        self._repository = repository
        self._business = business_repository
        self._documents = document_repository
        self._storage = storage
        self._processor = processor
        self._limits = limits
        self._catalog = catalog
        self._learning = learning
        self._candidates = candidates
        self._aliases = aliases
        self._schema_version = schema_version
        self._raw_ocr = raw_ocr
        self._vision = vision
        self._model_version = model_version
        self._projection = projection
        self._model_calls = model_call_recorder

    async def sources(self, context: TrustedTenantContext, offset: int, limit: int):
        self._require(context, MemoryPermission.READ)
        return await self._repository.sources(context.tenant_id, offset, limit)

    async def annotations(self, context: TrustedTenantContext, run_id: str):
        self._require(context, MemoryPermission.READ)
        await self._source(context.tenant_id, run_id)
        rows = await self._repository.annotations(context.tenant_id, run_id)
        active = await self._aliases.get_active_catalog_version(
            context.tenant_id, self._schema_version
        )
        indexed_versions = set()
        if self._projection is not None:
            for version in await self._projection.list_index_versions(context.tenant_id):
                index = await self._projection.get_index_version(context.tenant_id, version)
                if index is not None and index.is_valid and index.ready_for_activation:
                    indexed_versions.add(index.catalog_version)
        for row in rows:
            candidate = await self._candidates.get(context.tenant_id, row["candidate_id"])
            row["candidate_status"] = candidate.status.value if candidate else "unavailable"
            row["catalog_version"] = (
                candidate.promoted_catalog_version.value
                if candidate and candidate.promoted_catalog_version
                else None
            )
            row["active"] = bool(
                candidate
                and candidate.status is FieldAliasStatus.APPROVED
                and candidate.promoted_catalog_version == active
            )
            row["indexed"] = bool(
                candidate
                and candidate.status is FieldAliasStatus.APPROVED
                and candidate.promoted_catalog_version in indexed_versions
            )
        return rows

    async def annotation(self, context: TrustedTenantContext, run_id: str, annotation_id: str):
        self._require(context, MemoryPermission.READ)
        await self._source(context.tenant_id, run_id)
        row = await self._repository.annotation(context.tenant_id, run_id, annotation_id)
        candidate = await self._candidates.get(context.tenant_id, row["candidate_id"])
        active = await self._aliases.get_active_catalog_version(
            context.tenant_id, self._schema_version
        )
        row["candidate_status"] = candidate.status.value if candidate else "unavailable"
        row["catalog_version"] = (
            candidate.promoted_catalog_version.value
            if candidate and candidate.promoted_catalog_version
            else None
        )
        row["active"] = bool(
            candidate
            and candidate.status is FieldAliasStatus.APPROVED
            and candidate.promoted_catalog_version == active
        )
        row["indexed"] = False
        if (
            candidate
            and candidate.status is FieldAliasStatus.APPROVED
            and self._projection is not None
        ):
            for version in await self._projection.list_index_versions(context.tenant_id):
                index = await self._projection.get_index_version(context.tenant_id, version)
                if (
                    index
                    and index.is_valid
                    and index.ready_for_activation
                    and index.catalog_version == candidate.promoted_catalog_version
                ):
                    row["indexed"] = True
                    break
        return row

    async def source_detail(self, context: TrustedTenantContext, run_id: str):
        self._require(context, MemoryPermission.READ)
        run, document = await self._source(context.tenant_id, run_id)
        content = await self._storage.read(document.storage_uri)
        if not compare_digest(sha256(content).hexdigest(), document.checksum):
            raise ResourceNotFoundError("Document content is not available")
        inspected = await self._processor.inspect(
            UploadDocument(None, document.mime_type, content),
            self._limits,
        )
        return {
            "run_id": run_id,
            "document_id": document.document_id,
            "status": run.status.value,
            "mime_type": document.mime_type,
            "page_count": inspected.page_count,
        }

    async def page(self, context: TrustedTenantContext, run_id: str, page_number: int):
        self._require(context, MemoryPermission.READ)
        _, document = await self._source(context.tenant_id, run_id)
        content = await self._storage.read(document.storage_uri)
        if not compare_digest(sha256(content).hexdigest(), document.checksum):
            raise ResourceNotFoundError("Document content is not available")
        inspected = await self._processor.inspect(
            UploadDocument(None, document.mime_type, content),
            self._limits,
        )
        if page_number < 1 or page_number > inspected.page_count:
            raise BadRequestError("Page is outside the document")
        images = await self._processor.to_vision_images(content, inspected, self._limits)
        return images[page_number - 1], inspected.page_count

    async def ocr_boxes(self, context: TrustedTenantContext, run_id: str, page_number: int):
        self._require(context, MemoryPermission.SUBMIT_GOLD)
        image, _ = await self.page(context, run_id, page_number)
        if self._raw_ocr is None:
            # 原件归属及页码仍须验证；无OCR时人工框选继续可用。
            return []
        try:
            result = await self._raw_ocr.observe_raw((image,))
        except Exception:
            return []
        if result.status is OCRProviderStatus.UNAVAILABLE:
            return []
        boxes = []
        for item in result.observations:
            if item.bounding_box is None or item.page_number != image.page_number:
                continue
            box = self._normalized_box(item.bounding_box, image.width, image.height)
            if box is not None:
                boxes.append({"text": item.observed_text[:256], "bounding_box": box})
            if len(boxes) >= 200:
                break
        return boxes

    async def annotate(
        self,
        context: TrustedTenantContext,
        *,
        run_id: str,
        page_number: int,
        box: tuple[float, float, float, float],
        observed_label: str,
        canonical_field_path: str,
        reason: str,
    ):
        self._require(context, MemoryPermission.SUBMIT_GOLD)
        run, document = await self._source(context.tenant_id, run_id)
        image, _ = await self.page(context, run_id, page_number)
        normalized = normalize_field_label(observed_label.strip())
        if not normalized or len(observed_label) > 256 or not reason.strip() or len(reason) > 512:
            raise BadRequestError("Field alias annotation is incomplete")
        left, top, right, bottom = box
        if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
            raise BadRequestError("Annotation box is outside the page")
        definitions = await self._catalog.list_definitions(context.tenant_id)
        if not definitions or canonical_field_path not in {
            item.canonical_field_path for item in definitions if item.is_valid
        }:
            raise BadRequestError("Target field is not in the active Schema")
        payload = json.dumps(
            [
                context.tenant_id,
                run_id,
                document.checksum,
                page_number,
                [round(value, 6) for value in box],
                normalized,
                canonical_field_path,
                context.actor_id,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        annotation_id = sha256(payload.encode("utf-8")).hexdigest()
        evidence_id = sha256(f"alias-annotation:{annotation_id}".encode()).hexdigest()
        pixels = (
            int(left * image.width),
            int(top * image.height),
            max(int(right * image.width), int(left * image.width) + 1),
            max(int(bottom * image.height), int(top * image.height) + 1),
        )
        evidence = FieldBindingEvidence(
            evidence_id=evidence_id,
            document_id=document.document_id,
            page_number=page_number,
            image_reference=document.storage_uri,
            observed_label=observed_label.strip(),
            normalized_label=normalized,
            nearby_text=(),
            bounding_box=pixels,
        )
        learning = await self._learning.record_human_mapping(
            tenant_id=context.tenant_id,
            identity=run.identity,
            reviewer_id=context.actor_id,
            evidence=evidence,
            binding_decision_id=evidence_id,
            document_type=definitions[0].document_type,
            canonical_field_path=canonical_field_path,
            catalog_version=definitions[0].catalog_version,
            reason=reason.strip(),
            skip_canonical_label=True,
            template_features={
                "page_shape": "portrait" if image.height > image.width else "landscape",
                "label_grid_x": min(3, int((left + right) * 2)),
                "label_grid_y": min(3, int((top + bottom) * 2)),
            },
        )
        assert learning is not None
        saved = await self._repository.save_annotation(
            {
                "annotation_id": annotation_id,
                "tenant_id": context.tenant_id,
                "run_id": run_id,
                "document_id": document.document_id,
                "document_checksum": document.checksum,
                "reviewer_id": context.actor_id,
                "page_number": page_number,
                "box_json": dict(zip(("left", "top", "right", "bottom"), box)),
                "observed_label": observed_label.strip(),
                "canonical_field_path": canonical_field_path,
                "reason": reason.strip(),
                "candidate_id": learning.candidate.candidate_id,
                "created_at": datetime.now(UTC),
            }
        )
        return await self.annotation(context, run_id, saved["annotation_id"])

    async def enqueue_suggestions(self, context: TrustedTenantContext, run_id: str):
        self._require(context, MemoryPermission.SUBMIT_GOLD)
        if self._vision is None:
            raise ServiceUnavailableError("Vision extraction is not configured")
        run, _ = await self._source(context.tenant_id, run_id)
        job_id = sha256(
            f"alias-suggestions:{context.tenant_id}:{run_id}:{self._model_version}".encode()
        ).hexdigest()
        now = datetime.now(UTC)
        job = await self._repository.enqueue(
            {
                "job_id": job_id,
                "tenant_id": context.tenant_id,
                "run_id": run_id,
                "document_id": run.identity.document_id,
                "requested_by": context.actor_id,
                "status": "pending",
                "suggestions_json": [],
                "model_version": None,
                "failure_code": None,
                "attempt_count": 0,
                "lease_token": None,
                "lease_expires_at": None,
                "created_at": now,
                "updated_at": now,
            }
        )
        return self._public_job(job)

    async def suggestion_job(self, context: TrustedTenantContext, job_id: str):
        self._require(context, MemoryPermission.READ)
        return self._public_job(await self._repository.get_job(context.tenant_id, job_id))

    async def process_one(self) -> bool:
        job = await self._repository.claim()
        if job is None:
            return False
        if self._model_calls is not None:
            async with self._model_calls.bind(
                job["tenant_id"],
                "field_alias_suggestion",
                job["job_id"],
                run_id=job["run_id"],
            ):
                await self._process_claim(job)
        else:
            await self._process_claim(job)
        return True

    async def _process_claim(self, job: dict) -> None:
        try:
            if self._vision is None:
                raise ServiceUnavailableError("Vision extraction is not configured")
            run, document = await self._source(job["tenant_id"], job["run_id"])
            result = await self._vision.extract(
                document,
                InvoiceExtraction,
                job["tenant_id"],
                include_ocr=True,
                persist_artifacts=False,
                targeted_reread_mode="off",
            )
            suggestions = []
            for item in result.field_binding_evidence:
                if item.document_id != run.identity.document_id or not 1 <= item.page_number <= len(
                    result.page_quality
                ):
                    continue
                label = item.observed_label.strip()
                paths = [
                    path
                    for path in item.candidate_field_paths
                    if path in InvoiceExtraction.model_fields
                ]
                if not label or len(label) > 64 or _SENSITIVE_LABEL.search(label) or not paths:
                    continue
                quality = result.page_quality[item.page_number - 1]
                box = (
                    self._normalized_box(item.bounding_box, quality.width, quality.height)
                    if item.bounding_box is not None
                    else None
                )
                if box is None:
                    continue
                suggestions.append(
                    {
                        "page_number": item.page_number,
                        "observed_label": label,
                        "bounding_box": box,
                        "candidate_field_paths": paths[:19],
                    }
                )
                if len(suggestions) >= 100:
                    break
            await self._repository.finish(job, suggestions, self._model_version)
            if self._model_calls is not None:
                self._model_calls.record_decision(
                    operation="field_alias_suggestion",
                    identity_key=job["job_id"],
                    outcome="proposed",
                    candidate_count=len(suggestions),
                )
        except Exception as exc:
            await self._repository.fail(job, type(exc).__name__)

    async def _source(self, tenant_id: str, run_id: str):
        run = await self._business.get_run(run_id, tenant_id)
        if run is None:
            raise ResourceNotFoundError("Extraction run was not found")
        document = await self._documents.get_document(run.identity.document_id, tenant_id)
        if document is None or document.storage_status != "available":
            raise ResourceNotFoundError("Document was not found")
        return run, document

    @staticmethod
    def _normalized_box(
        box: tuple[int, int, int, int], width: int, height: int
    ) -> tuple[float, float, float, float] | None:
        if width <= 0 or height <= 0:
            return None
        left, top, right, bottom = box
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            return None
        return left / width, top / height, right / width, bottom / height

    @staticmethod
    def _require(context: TrustedTenantContext, permission: MemoryPermission) -> None:
        if not context.permits(permission) and not (
            permission is MemoryPermission.READ and context.permits(MemoryPermission.SUBMIT_GOLD)
        ):
            raise ForbiddenError("Field alias annotation permission is required")

    @staticmethod
    def _public_job(job: dict):
        return {
            key: job[key]
            for key in (
                "job_id",
                "run_id",
                "document_id",
                "status",
                "suggestions_json",
                "model_version",
                "failure_code",
                "attempt_count",
                "created_at",
                "updated_at",
            )
        }
