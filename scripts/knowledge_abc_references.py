"""授权后的只读事实适配；本模块不创建连接、模型或业务容器。"""

import json
import re
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256

from invoice_intelligence.application.errors import (
    ApplicationServiceError,
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from invoice_intelligence.application.ports.document_repository import DocumentReferenceRepository
from invoice_intelligence.application.ports.examples import ReviewedExampleRepository
from invoice_intelligence.application.ports.memory_gold import (
    GoldAnnotationRepository,
    GoldObjectStore,
)
from invoice_intelligence.application.services.memory_benefit_evaluation import FrozenInvoiceGold
from invoice_intelligence.domain.examples import ExampleLabelType
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.null_semantics import is_null_literal
from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name
from scripts.knowledge_abc import (
    ABCManifest,
    Artifact,
    ReferenceClaim,
    ReferenceField,
    canonical_digest,
)

COMPARISON_POLICY = "abc-typed-value-v1"


def field_value_digest(field_path: str, value: object) -> str:
    """比较键只供本地评估；保留编号标点，不改写原事实。"""
    if field_path not in InvoiceExtraction.model_fields:
        raise ValueError("reference_field_unknown")
    values = dict.fromkeys(InvoiceExtraction.model_fields)
    values[field_path] = None if is_null_literal(value) else value
    try:
        invoice = InvoiceExtraction.model_validate(values)
    except ValueError:
        raise ValueError("reference_field_value_invalid") from None
    typed = getattr(invoice, field_path)
    if isinstance(typed, Decimal):
        text = format(typed, "f")
        value = "0" if typed == 0 else text.rstrip("0").rstrip(".") if "." in text else text
    elif field_path in PARTY_NAME_FIELDS and isinstance(typed, str):
        value = comparable_party_name(typed)
    else:
        value = invoice.model_dump(mode="json")[field_path]
    return canonical_digest({"policy": COMPARISON_POLICY, "field": field_path, "value": value})


class ReferenceRead(Artifact):
    tenant_id: str
    document_id: str
    document_checksum: str
    claim: ReferenceClaim | None = None
    exclusion_code: str | None = None
    fact_snapshot_rechecked: bool = False
    independence_verified: bool = False


def bind_reference_reads(manifest: ABCManifest, reads_by_case) -> ABCManifest:
    """将采集结果接入原清单，重新校验；不提升权威／独立性或改冻结时间。"""
    cases = {case.case_id: case for case in manifest.cases}
    if not set(reads_by_case) <= set(cases):
        raise ValueError("reference_case_unknown")
    if manifest.common.comparison_policy_version != COMPARISON_POLICY:
        raise ValueError("reference_comparison_policy_mismatch")
    payload = manifest.model_dump(mode="json")
    for case in payload["cases"]:
        claims = {item["source_id"]: item for item in case["references"]}
        for read in reads_by_case.get(case["case_id"], ()):
            if (
                read.tenant_id != manifest.tenant_id
                or read.document_checksum != case["document_checksum"]
                or not read.fact_snapshot_rechecked
            ):
                raise ValueError("reference_scope_or_snapshot_mismatch")
            if read.claim is None:
                continue
            claim = read.claim.model_dump(mode="json")
            if (
                claim["document_checksum"] != case["document_checksum"]
                or claim["comparison_policy_version"] != COMPARISON_POLICY
            ):
                raise ValueError("reference_claim_binding_mismatch")
            existing = claims.get(claim["source_id"])
            if existing is not None and existing != claim:
                raise ValueError("reference_source_changed")
            claims[claim["source_id"]] = claim
        case["references"] = list(claims.values())
    return ABCManifest.model_validate(payload)


class ReferenceFactAdapter:
    """只调用注入的既有读取Port；不把采集候选自动升级为独立Gold。"""

    def __init__(
        self,
        *,
        documents: DocumentReferenceRepository,
        gold: GoldAnnotationRepository,
        objects: GoldObjectStore,
        examples: ReviewedExampleRepository,
    ):
        self.documents, self.gold, self.objects, self.examples = documents, gold, objects, examples

    @staticmethod
    def _require(context, permission, checksum):
        if not context.permits(permission):
            raise ForbiddenError("Reference read permission is required")
        if not re.fullmatch(r"[a-f0-9]{64}", checksum):
            raise ResourceConflictError("reference_document_checksum_invalid")

    async def _document(self, context, document_id, checksum):
        document = await self.documents.get_document(document_id, context.tenant_id)
        if document is None or document.document_id != document_id:
            raise ResourceNotFoundError("Reference source was not found")
        if document.checksum != checksum or document.storage_status != "available":
            raise ResourceConflictError("reference_document_changed")
        return document

    @staticmethod
    async def _safe_read(operation):
        try:
            return await operation
        except ApplicationServiceError:
            raise
        except Exception:
            raise ServiceUnavailableError("reference_read_unavailable") from None

    async def frozen_gold(
        self, context: TrustedTenantContext, document_id: str, *, expected_checksum
    ):
        self._require(context, MemoryPermission.READ_EVALUATION, expected_checksum)
        return await self._safe_read(self._frozen_gold(context, document_id, expected_checksum))

    async def _frozen_gold(self, context, document_id, checksum):
        document = await self._document(context, document_id, checksum)
        fact = await self.gold.get_case(context.tenant_id, document_id)
        if fact is None or fact.document_id != document_id:
            raise ResourceNotFoundError("Reference source was not found")
        if fact.versions.get("schema_version") != "5.0.0":
            raise ResourceConflictError("legacy_reference_requires_explicit_conversion")
        if (
            fact.status != "frozen"
            or fact.document_checksum != checksum
            or not fact.gold_ref
            or not fact.gold_checksum
            or not fact.adjudicator_id
            or not fact.frozen_at
        ):
            raise ResourceConflictError("reference_freeze_incomplete")
        frozen_fact = deepcopy(fact)
        content = await self.objects.get(context.tenant_id, fact.gold_ref, fact.gold_checksum)
        if len(content) > 16 * 1024**2 or sha256(content).hexdigest() != fact.gold_checksum:
            raise ResourceConflictError("reference_object_checksum_invalid")

        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate_reference_key")
                result[key] = value
            return result

        try:
            payload = json.loads(content.decode("utf-8"), object_pairs_hook=unique)
            frozen = FrozenInvoiceGold.from_row(payload, document)
            if (
                frozen.case_id != document_id
                or frozen.template_group != fact.template_group
                or any(payload.get(key) != value for key, value in fact.versions.items())
            ):
                raise ValueError("reference_object_binding_mismatch")
        except (ValueError, TypeError, AttributeError, UnicodeError):
            raise ResourceConflictError("reference_object_invalid") from None
        fields = {}
        for path, item in payload["fields"].items():
            state = item["state"]
            if state == "present" and is_null_literal(item["value"]):
                state = "absent"
            fields[path] = ReferenceField(
                state=state, value_digest=field_value_digest(path, item["value"])
            )
        await self._document(context, document_id, checksum)
        if await self.gold.get_case(context.tenant_id, document_id) != frozen_fact:
            raise ResourceConflictError("reference_fact_changed")
        claim = ReferenceClaim(
            source_id="gold:" + sha256(document_id.encode()).hexdigest(),
            source_kind="frozen_gold",
            source_checksum=fact.gold_checksum,
            document_checksum=checksum,
            schema_version="5.0.0",
            comparison_policy_version=COMPARISON_POLICY,
            confirmed_by="actor:" + sha256(fact.adjudicator_id.encode()).hexdigest(),
            confirmed_at=fact.frozen_at,
            fields=fields,
        )
        return ReferenceRead(
            tenant_id=context.tenant_id,
            document_id=document_id,
            document_checksum=checksum,
            claim=claim,
            fact_snapshot_rechecked=True,
        )

    async def reviewed_example(
        self, context: TrustedTenantContext, example_id: str, *, expected_checksum
    ):
        self._require(context, MemoryPermission.GOVERN, expected_checksum)
        return await self._safe_read(self._reviewed_example(context, example_id, expected_checksum))

    @staticmethod
    def _review_snapshot(example):
        return {
            "example_id": example.example_id,
            "tenant_id": example.tenant_id,
            "document_id": example.document_id,
            "schema_version": example.schema_version,
            "is_reviewed": example.is_reviewed,
            "is_valid": example.is_valid,
            "label_type": example.label_type.value,
            "field_path": example.field_path,
            "reviewed_value": example.reviewed_value,
            "reviewer_id": example.reviewer_id,
            "created_at": example.created_at.isoformat(),
            "fingerprint": example.fingerprint,
        }

    async def _reviewed_example(self, context, example_id, checksum):
        example = await self.examples.get_for_governance(context.tenant_id, example_id)
        if (
            example is None
            or example.tenant_id != context.tenant_id
            or example.example_id != example_id
        ):
            raise ResourceNotFoundError("Reference source was not found")
        document = await self._document(context, example.document_id, checksum)
        if example.schema_version != "5.0.0":
            raise ResourceConflictError("legacy_reference_requires_explicit_conversion")
        if not example.is_reviewed or not example.is_valid:
            raise ResourceConflictError("reference_review_unqualified")
        snapshot = self._review_snapshot(example)
        exclusion = None
        if example.label_type is ExampleLabelType.CONFIRMED_INCORRECT:
            exclusion = "negative_reference_has_no_truth"
        elif example.reviewed_value is None or is_null_literal(example.reviewed_value):
            exclusion = "review_null_presence_unknown"
        fields = (
            {}
            if exclusion
            else {
                example.field_path: ReferenceField(
                    state="present",
                    value_digest=field_value_digest(example.field_path, example.reviewed_value),
                )
            }
        )
        await self._document(context, document.document_id, checksum)
        reread = await self.examples.get_for_governance(context.tenant_id, example_id)
        if reread is None or self._review_snapshot(reread) != snapshot:
            raise ResourceConflictError("reference_fact_changed")
        claim = (
            None
            if exclusion
            else ReferenceClaim(
                source_id="review:" + sha256(example_id.encode()).hexdigest(),
                source_kind=(
                    "review_corrected"
                    if example.label_type is ExampleLabelType.CORRECTED
                    else "confirmed_correct"
                ),
                source_checksum=canonical_digest(snapshot),
                document_checksum=checksum,
                schema_version="5.0.0",
                comparison_policy_version=COMPARISON_POLICY,
                confirmed_by="actor:" + sha256(example.reviewer_id.encode()).hexdigest(),
                confirmed_at=example.created_at,
                fields=fields,
            )
        )
        return ReferenceRead(
            tenant_id=context.tenant_id,
            document_id=document.document_id,
            document_checksum=checksum,
            claim=claim,
            exclusion_code=exclusion,
            fact_snapshot_rechecked=True,
        )
