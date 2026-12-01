"""已完成审核的独立更正；不恢复或改写原 Workflow。"""

import json
from dataclasses import asdict, replace
from datetime import datetime
from hashlib import sha256
from typing import Any

from pydantic import BaseModel, ValidationError

from invoice_intelligence.application.errors import (
    BadRequestError,
    ForbiddenError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from invoice_intelligence.application.ports.review_revisions import ReviewRevisionRepository
from invoice_intelligence.application.services.field_association_contract import saved_review_boxes
from invoice_intelligence.domain.field_semantics import FieldBindingReviewDecision
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.domain.workflow import (
    CorrectionEvent,
    FieldReviewDecision,
    HumanCorrection,
    HumanReviewAction,
    ReviewField,
    ReviewRequest,
)


def digest(value: Any) -> str:
    return sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode()
    ).hexdigest()


class ReviewRevisionService:
    def __init__(
        self,
        *,
        repository: ReviewRevisionRepository,
        queries: Any,
        documents: Any,
        recoveries: Any,
        admissions: Any,
        codec: Any,
        applier: Any,
        validator: Any,
        binding: Any,
        artifacts: Any,
        schema: type[BaseModel],
    ) -> None:
        self._repository = repository
        self._queries, self._documents = queries, documents
        self._recoveries, self._admissions = recoveries, admissions
        self._codec, self._applier, self._validator = codec, applier, validator
        self._binding, self._artifacts, self._schema = binding, artifacts, schema

    @staticmethod
    def _require(context: TrustedTenantContext) -> None:
        if not context.permits(MemoryPermission.GOVERN):
            raise ForbiddenError("Review revision requires memory governance permission")

    async def get(self, context: TrustedTenantContext, run_id: str) -> dict[str, Any]:
        self._require(context)
        state = await self._repository.context(context.tenant_id, run_id)
        state["field_definitions"] = [
            {"field_path": path, "title": field.title or path}
            for path, field in self._schema.model_fields.items()
        ]
        return state

    async def preview(
        self, context: TrustedTenantContext, run_id: str, fields: tuple[str, ...]
    ) -> dict[str, Any]:
        state = await self.get(context, run_id)
        self._fields(fields)
        ids = {s["example_id"] for s in state["sources"] if s["field_path"] in fields}
        return {
            "snapshot": state["snapshot"],
            "can_reopen": state["can_reopen"],
            "sources": [s for s in state["sources"] if s["example_id"] in ids],
            "index_members": [p for p in state["index_members"] if p["example_id"] in ids],
            "alias_candidates": [a for a in state["alias_candidates"] if a["field_path"] in fields],
        }

    def _fields(self, fields: tuple[str, ...]) -> None:
        if (
            not fields
            or len(fields) != len(set(fields))
            or set(fields) - self._schema.model_fields.keys()
        ):
            raise BadRequestError("Select unique fields from the current Schema")

    async def begin(
        self,
        context: TrustedTenantContext,
        run_id: str,
        *,
        fields: tuple[str, ...],
        reason: str,
        snapshot: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._require(context)
        self._fields(fields)
        if not reason.strip() or not idempotency_key.strip():
            raise BadRequestError("Review revision requires a reason and idempotency key")
        return await self._repository.begin(
            context.tenant_id,
            run_id,
            actor_id=context.actor_id,
            trace_id=context.trace_id,
            fields=tuple(sorted(fields)),
            reason=reason.strip(),
            snapshot=snapshot,
            key_hash=digest([context.tenant_id, context.actor_id, idempotency_key]),
        )

    async def submit(
        self,
        context: TrustedTenantContext,
        run_id: str,
        task_id: str,
        *,
        revision: int,
        fields: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self._require(context)
        state = await self.get(context, run_id)
        task = next((t for t in state["history"] if t["task_id"] == task_id), None)
        if task is None:
            raise ResourceNotFoundError("Review revision was not found")
        if task["actor_id"] != context.actor_id:
            raise ResourceConflictError("Review revision belongs to another reviewer")
        paths = tuple(item["field_path"] for item in fields)
        if len(set(paths)) != len(paths) or set(paths) != set(task["fields"]):
            raise BadRequestError("Submit exactly the selected review revision fields")
        request_hash = digest(sorted(fields, key=lambda item: item["field_path"]))
        if task["submission"] is None:
            if task["revision"] != revision:
                raise ResourceConflictError("Review revision changed; refresh")
            payload = await self._prepare(context, state, task, fields)
        else:
            payload = task["submission"]
        saved = await self._repository.submit(
            context.tenant_id,
            run_id,
            task_id,
            actor_id=context.actor_id,
            revision=revision,
            request_hash=request_hash,
            payload=payload,
        )
        if saved["status"] != "completed":
            return await self.recover(context, run_id, task_id)
        return saved

    async def _prepare(
        self,
        context: TrustedTenantContext,
        state: dict[str, Any],
        task: dict[str, Any],
        fields: list[dict[str, Any]],
    ) -> dict[str, Any]:
        baseline = self._codec.load(task["baseline"], self._schema)
        if baseline.invoice is None:
            raise ResourceConflictError("Saved reviewed invoice is unavailable")
        old_values = baseline.invoice.model_dump(mode="json")
        values = {**old_values, **{f["field_path"]: f["value"] for f in fields}}
        try:
            values = self._schema.model_validate(values).model_dump(mode="json")
        except ValidationError as exc:
            raise BadRequestError("Corrected values do not match the Schema") from exc
        decisions = tuple(
            FieldReviewDecision(
                f["field_path"],
                HumanReviewAction.CONFIRM_CORRECT
                if values[f["field_path"]] == old_values[f["field_path"]]
                else HumanReviewAction.CORRECT,
                task["reason"],
                None,
            )
            for f in fields
        )
        correction = HumanCorrection(
            values if any(d.action is HumanReviewAction.CORRECT for d in decisions) else None,
            decisions,
            context.actor_id,
            self._schema.__name__,
            review_revision_id=task["task_id"],
        )
        document = await self._documents.get_document(state["document_id"], context.tenant_id)
        if document is None or document.checksum != state["document_checksum"]:
            raise ResourceConflictError("Source document checksum changed")
        if not await self._artifacts.verify_original_content(
            document.storage_uri, document.checksum
        ):
            raise ResourceConflictError("Source original is unavailable or damaged")
        request = ReviewRequest(
            tuple(
                ReviewField(
                    f["field_path"],
                    old_values[f["field_path"]],
                    (),
                    (),
                    (),
                    "重新审核",
                )
                for f in fields
            )
        )
        reviewed, events = self._applier.apply(
            baseline, correction, request, self._schema, document
        )
        events = tuple(
            replace(e, created_at=datetime.fromisoformat(task["created_at"])) for e in events
        )
        links = {link.evidence_id: link for link in baseline.field_binding_evidence}
        binding_decisions = []
        selected_ids = [f["evidence_id"] for f in fields if f.get("evidence_id") is not None]
        if len(selected_ids) != len(set(selected_ids)):
            raise BadRequestError("The same observation cannot bind multiple revised fields")
        for item in fields:
            evidence_id, reference = item.get("evidence_id"), item.get("ocr_reference")
            if (evidence_id is None) != (reference is None):
                raise BadRequestError("Select both label observation and OCR value box")
            if evidence_id is None:
                continue
            if values[item["field_path"]] is None:
                raise BadRequestError("A missing value cannot select an OCR value box")
            source = links.get(evidence_id)
            if (
                source is None
                or source.document_id != state["document_id"]
                or reference not in {b.reference_id for b in saved_review_boxes(source)}
            ):
                raise BadRequestError("Selected evidence is outside the saved Run")
            if self._binding is None:
                raise ResourceConflictError("Field binding service is unavailable")
            decision = FieldBindingReviewDecision(
                evidence_id=evidence_id,
                selected_canonical_field_path=item["field_path"],
                selected_association_index=None,
                selected_ocr_reference=reference,
                reason=task["reason"],
                action="map",
            )
            run = await self._queries.get_run(state["run_id"], context.tenant_id)
            links[evidence_id] = await self._binding.confirm_reviewed_binding(
                tenant_id=context.tenant_id,
                identity=run.identity,
                reviewer_id=context.actor_id,
                invoice=reviewed.invoice,
                evidence=source,
                review=decision,
                document_evidence=tuple(links.values()),
                allow_re_review=True,
                record_alias_candidate=False,
            )
            binding_decisions.append(decision)
        reviewed = replace(reviewed, field_binding_evidence=tuple(links.values()))
        correction = replace(correction, field_bindings=tuple(binding_decisions))
        gate = self._validator.validate(reviewed)
        return json.loads(
            json.dumps(
                {
                    "result": self._codec.dump(reviewed),
                    "review": asdict(correction),
                    "events": [asdict(e) for e in events],
                    "document_checksum": document.checksum,
                    "gate": {
                        "route": gate.route.value,
                        "fields": [
                            {
                                "field_path": d.field_path,
                                "route": d.route.value,
                                "failed_rules": [
                                    s.rule for s in d.signals if s.verdict.value != "passed"
                                ],
                            }
                            for d in gate.field_decisions
                        ],
                    },
                    "formal_qualification": False,
                },
                ensure_ascii=False,
                default=str,
            )
        )

    async def recover(
        self, context: TrustedTenantContext, run_id: str, task_id: str
    ) -> dict[str, Any]:
        state = await self.get(context, run_id)
        task = next((t for t in state["history"] if t["task_id"] == task_id), None)
        if task is None:
            raise ResourceNotFoundError("Review revision was not found")
        if task["actor_id"] != context.actor_id:
            raise ResourceConflictError("Review revision belongs to another reviewer")
        if task["status"] == "completed":
            return task
        payload = task["submission"]
        if payload is None:
            raise ResourceConflictError("No submitted review revision to recover")
        data = payload["review"]
        correction = HumanCorrection(
            corrected_invoice=data["corrected_invoice"],
            fields=tuple(
                FieldReviewDecision(**{**f, "action": HumanReviewAction(f["action"])})
                for f in data["fields"]
            ),
            reviewer_id=data["reviewer_id"],
            document_type=data["document_type"],
            field_bindings=tuple(FieldBindingReviewDecision(**f) for f in data["field_bindings"]),
            review_revision_id=task_id,
        )
        events = tuple(
            CorrectionEvent(**{**e, "created_at": datetime.fromisoformat(e["created_at"])})
            for e in payload["events"]
        )
        document = await self._documents.get_document(state["document_id"], context.tenant_id)
        if document is None or document.checksum != payload["document_checksum"]:
            raise ResourceConflictError("Source document checksum changed")
        run = await self._queries.get_run(run_id, context.tenant_id)
        facts = await self._admissions.record_review_facts(
            identity=run.identity,
            tenant_id=context.tenant_id,
            document=document,
            original_result=self._codec.load(task["baseline"], self._schema),
            reviewed_result=self._codec.load(payload["result"], self._schema),
            review=correction,
            correction_events=events,
        )
        outcome = await self._admissions.materialize_review_candidates(
            tenant_id=context.tenant_id,
            recovery_id=facts.recovery_id,
            worker_id="review-revision-api",
        )
        if outcome.status.value == "completed":
            await self._repository.complete(
                context.tenant_id, task_id, facts.recovery_id, outcome.example_ids
            )
        state = await self.get(context, run_id)
        return next(t for t in state["history"] if t["task_id"] == task_id)
