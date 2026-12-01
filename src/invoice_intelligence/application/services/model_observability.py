"""Capture remote attempts in a trusted task scope without invoice content."""

import logging
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import uuid4

from invoice_intelligence.application.ports.model_observability import (
    ModelCallEvent,
    ModelCallRepository,
    ModelDecisionEvent,
)
from invoice_intelligence.application.ports.model_response_artifacts import (
    ModelResponseArtifactReference,
    ModelResponseArtifactStore,
)
from invoice_intelligence.domain.extraction import VisionPromptContext

_LOGGER = logging.getLogger(__name__)
_SAFE_CODE = re.compile(r"[a-z][a-z0-9._]{0,63}\Z")


def vision_request_identity(
    document_id: str, output_schema: type[Any], context: VisionPromptContext,
) -> str:
    stage = (
        "batch_location" if context.focus_field_paths else
        "memory_extract" if context.reviewed_examples is not None else "baseline"
    )
    return sha256(f"vision-v1\0{document_id}\0{stage}".encode()).hexdigest()


@dataclass(slots=True)
class _Scope:
    tenant_id: str
    source_type: str
    source_id: str
    run_id: str | None
    batch_id: str | None
    trace_id: str | None
    execution_id: str = field(default_factory=lambda: uuid4().hex)
    calls: int = 0
    attempts: dict[int, int] = field(default_factory=dict)
    events: list[ModelCallEvent] = field(default_factory=list)
    decisions: list[ModelDecisionEvent] = field(default_factory=list)


class ModelCallRecorder:
    def __init__(
        self, repository: ModelCallRepository,
        response_artifacts: ModelResponseArtifactStore | None = None,
    ) -> None:
        self._repository = repository
        self._response_artifacts = response_artifacts
        self._active: ContextVar[_Scope | None] = ContextVar("model_call_scope", default=None)

    @asynccontextmanager
    async def bind(
        self, tenant_id: str, source_type: str, source_id: str, *,
        run_id: str | None = None, batch_id: str | None = None,
        trace_id: str | None = None,
    ) -> AsyncIterator[None]:
        if not tenant_id or not source_type or not source_id:
            raise ValueError("Model call scope requires trusted tenant and source")
        scope = _Scope(tenant_id, source_type, source_id, run_id, batch_id, trace_id)
        token = self._active.set(scope)
        try:
            yield
        finally:
            self._active.reset(token)
            if scope.events:
                try:
                    await self._repository.save_events(tuple(scope.events))
                except Exception as exc:
                    _LOGGER.error("model_call_persistence_failed", extra={
                        "source_type": source_type, "source_id": source_id,
                        "error_type": type(exc).__name__,
                    })
            if scope.decisions:
                await self.flush_decisions(scope)

    async def flush_decisions(self, scope: _Scope | None = None) -> bool:
        current = scope or self._active.get()
        if current is None or not current.decisions:
            return True
        pending = tuple(current.decisions)
        try:
            await self._repository.save_decisions(pending)
        except Exception as exc:
            _LOGGER.error("model_decision_persistence_failed", extra={
                "source_type": current.source_type, "source_id": current.source_id,
                "error_type": type(exc).__name__,
            })
            return False
        del current.decisions[:len(pending)]
        return True

    def begin_call(self) -> int:
        scope = self._active.get()
        if scope is None:
            return 0
        scope.calls += 1
        return scope.calls

    async def retain_response(
        self, *, operation: str, provider: str, model: str, content: str | None,
        usage: Mapping[str, object] | None, request_id: str | None,
        call_number: int = 0, attempt_number: int = 1,
        trace_id: str | None = None,
    ) -> ModelResponseArtifactReference | None:
        scope = self._active.get()
        fields = {**self.diagnostic_context(), "operation": operation,
                  "call_number": call_number, "attempt_number": attempt_number,
                  "trace_id": trace_id or (scope.trace_id if scope else None),
                  "failure_stage": "response_artifact_retention"}
        if scope is None or self._response_artifacts is None:
            _LOGGER.warning("model_response_artifact_gap", extra={
                **fields, "artifact_status": "scope_missing" if scope is None else "unconfigured",
            })
            return None
        try:
            reference = await self._response_artifacts.store_response(
                tenant_id=scope.tenant_id, source_type=scope.source_type,
                source_id=scope.source_id, run_id=scope.run_id, batch_id=scope.batch_id,
                trace_id=trace_id or scope.trace_id,
                response_key=f"{scope.execution_id}:{call_number}:{attempt_number}:{uuid4().hex}",
                operation=operation, provider=provider, model=model, content=content,
                usage=usage, request_id=request_id,
                execution_id=scope.execution_id, call_number=call_number,
                attempt_number=attempt_number,
            )
        except Exception as exc:
            _LOGGER.warning("model_response_artifact_gap", extra={
                **fields, "artifact_status": "failed", "error_type": type(exc).__name__,
            })
            return None
        _LOGGER.info("model_response_artifact_saved", extra={
            **self.diagnostic_context(), "operation": operation,
            "trace_id": trace_id or scope.trace_id,
            "stage": "response_artifact_retention", "artifact_status": "saved",
            "call_number": call_number, "attempt_number": attempt_number,
            "artifact_id": reference.object_id, "artifact_checksum": reference.checksum,
        })
        return reference

    async def reserve_request(
        self, identity: str, *, provider: str, model_version: str,
    ) -> int | None:
        """发送前持久化累计计数；发布授权门禁由 Repository 核验。"""
        scope = self._active.get()
        if scope is None:
            return None
        # 同一 Run 在新任务或审核恢复中继续消耗原预算，不按 Worker 身份重置。
        request_scope = (
            ("run", scope.run_id) if scope.run_id is not None
            else (scope.source_type, scope.source_id)
        )
        digest = sha256("\0".join((
            scope.tenant_id, *request_scope, identity,
            provider, model_version,
        )).encode()).hexdigest()
        event = ModelCallEvent(
            event_id=digest, tenant_id=scope.tenant_id,
            source_type=scope.source_type, source_id=scope.source_id,
            batch_id=scope.batch_id, run_id=scope.run_id, trace_id=scope.trace_id,
            operation="request_budget", provider=provider, model_version=model_version,
            execution_id=digest[:32], call_number=0, attempt_number=0,
            outcome="reserved", latency_ms=0.0, input_tokens=None,
            output_tokens=None, estimated_cost=None, occurred_at=datetime.now(UTC),
        )
        return await self._repository.reserve_request(event, limit=None)

    def diagnostic_context(self) -> dict[str, str | None]:
        scope = self._active.get()
        if scope is None:
            return {}
        return {
            "tenant_id": scope.tenant_id,
            "source_type": scope.source_type,
            "source_id": scope.source_id,
            "run_id": scope.run_id,
            "batch_id": scope.batch_id,
            "trace_id": scope.trace_id,
        }

    def associate_run(self, run_id: str) -> None:
        scope = self._active.get()
        if scope is not None:
            scope.run_id = run_id

    def record(
        self, *, call_number: int, operation: str,
        provider: str, model_version: str, outcome: str, latency_ms: float,
        input_tokens: int | None = None, output_tokens: int | None = None,
        estimated_cost: float | None = None,
    ) -> None:
        scope = self._active.get()
        if scope is None or call_number <= 0:
            return
        attempt_number = scope.attempts.get(call_number, 0) + 1
        scope.attempts[call_number] = attempt_number
        identity = "\0".join((scope.tenant_id, scope.source_type, scope.source_id,
                               scope.execution_id, str(call_number),
                               str(attempt_number), operation))
        scope.events.append(ModelCallEvent(
            event_id=sha256(identity.encode()).hexdigest(), tenant_id=scope.tenant_id,
            source_type=scope.source_type, source_id=scope.source_id,
            batch_id=scope.batch_id, run_id=scope.run_id,
            trace_id=scope.trace_id, operation=operation,
            provider=provider, model_version=model_version,
            execution_id=scope.execution_id, call_number=call_number,
            attempt_number=attempt_number, outcome=outcome, latency_ms=latency_ms,
            input_tokens=input_tokens, output_tokens=output_tokens,
            estimated_cost=estimated_cost, occurred_at=datetime.now(UTC),
        ))

    def record_decision(
        self, *, operation: str, identity_key: str, outcome: str,
        proposal_id: str | None = None,
        candidate_count: int = 0, blocker_codes: tuple[str, ...] = (),
        evidence_id: str | None = None, field_path: str | None = None,
    ) -> None:
        scope = self._active.get()
        if scope is None:
            return
        if not _SAFE_CODE.fullmatch(operation) or not _SAFE_CODE.fullmatch(outcome):
            raise ValueError("Model decision operation/outcome must be safe codes")
        if candidate_count < 0 or candidate_count > 100:
            raise ValueError("Model decision candidate count is invalid")
        codes = tuple(code for code in blocker_codes[:16] if _SAFE_CODE.fullmatch(code))
        identity = (
            (scope.tenant_id, operation, proposal_id)
            if proposal_id is not None else
            (scope.tenant_id, scope.source_type, scope.source_id, operation, identity_key)
        )
        digest = sha256("\0".join(identity).encode()).hexdigest()
        scope.decisions.append(ModelDecisionEvent(
            event_id=digest, tenant_id=scope.tenant_id,
            source_type=scope.source_type, source_id=scope.source_id,
            batch_id=scope.batch_id, run_id=scope.run_id, operation=operation,
            proposal_id=proposal_id,
            evidence_id=evidence_id, field_path=field_path,
            outcome=outcome, candidate_count=candidate_count,
            blocker_codes=codes, occurred_at=datetime.now(UTC),
        ))

    async def link_human_decision(
        self, tenant_id: str, *, operation: str, proposal_id: str,
        fact_type: str, fact_id: str, outcome: str,
        run_id: str | None = None, batch_id: str | None = None,
        source_id: str | None = None, revision: int | None = None,
        decided_at: datetime | None = None,
    ) -> bool:
        try:
            return await self._repository.link_human_decision(
                tenant_id, operation=operation, proposal_id=proposal_id,
                run_id=run_id, batch_id=batch_id, source_id=source_id,
                fact_type=fact_type, fact_id=fact_id, outcome=outcome,
                revision=revision, decided_at=decided_at or datetime.now(UTC),
            )
        except Exception as exc:
            _LOGGER.error("model_human_link_persistence_failed", extra={
                "fact_type": fact_type, "error_type": type(exc).__name__,
            })
            return False
