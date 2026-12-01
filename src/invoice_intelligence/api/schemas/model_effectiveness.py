"""Content-free model operation query contracts."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class ModelCallSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_type: str
    operation: str
    provider: str
    model_version: str
    attempt_count: int
    logical_call_count: int
    success_attempt_count: int
    average_latency_ms: float
    input_tokens: int | None
    output_tokens: int | None
    estimated_cost: float | None
    known_token_attempt_count: int
    known_cost_attempt_count: int


class ModelCallOverviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    since: datetime
    until: datetime
    groups: tuple[ModelCallSummaryResponse, ...]


class ModelCallEventResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    event_id: str
    source_type: str
    source_id: str
    batch_id: str | None
    run_id: str | None
    trace_id: str | None
    operation: str
    provider: str
    model_version: str
    execution_id: str
    call_number: int
    attempt_number: int
    outcome: str
    latency_ms: float
    input_tokens: int | None
    output_tokens: int | None
    estimated_cost: float | None
    occurred_at: datetime


class ModelCallEventListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    since: datetime
    until: datetime
    events: tuple[ModelCallEventResponse, ...]
    has_more: bool


class ModelHumanDecisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    model_event_id: str
    fact_type: str
    fact_id: str
    outcome: str
    revision: int | None
    decided_at: datetime


class ModelDecisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    event_id: str
    source_type: str
    source_id: str
    batch_id: str | None
    run_id: str | None
    operation: str
    proposal_id: str | None
    evidence_id: str | None
    field_path: str | None
    outcome: str
    candidate_count: int
    blocker_codes: tuple[str, ...]
    occurred_at: datetime
    human_decisions: tuple[ModelHumanDecisionResponse, ...] = ()


class ModelDecisionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    since: datetime
    until: datetime
    decisions: tuple[ModelDecisionResponse, ...]
