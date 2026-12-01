from typing import Annotated

from fastapi import APIRouter, Header, Path, status

from invoice_intelligence.api.dependencies import (
    TransactionAnalysisDependency,
    TrustedTenantContextDependency,
)
from invoice_intelligence.api.schemas.common import STANDARD_ERROR_RESPONSES
from invoice_intelligence.api.schemas.transactions import (
    TransactionAssessmentResponse,
    TransactionCandidateRequest,
    TransactionReviewRequest,
)

router = APIRouter(prefix="/transactions", tags=["transaction-analysis"])


@router.get(
    "/candidates/{candidate_id}",
    response_model=TransactionAssessmentResponse,
    responses=STANDARD_ERROR_RESPONSES,
)
async def get_candidate(
    candidate_id: Annotated[str, Path(min_length=1, max_length=64)],
    context: TrustedTenantContextDependency,
    service: TransactionAnalysisDependency,
) -> TransactionAssessmentResponse:
    result = await service.get(context, candidate_id=candidate_id)
    return TransactionAssessmentResponse.from_domain(result)


@router.post(
    "/candidates/analyze",
    response_model=TransactionAssessmentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def analyze_candidate(
    payload: TransactionCandidateRequest,
    context: TrustedTenantContextDependency,
    service: TransactionAnalysisDependency,
    idempotency_key: str = Header(..., min_length=8, max_length=256),
) -> TransactionAssessmentResponse:
    result = await service.analyze(context, run_id=payload.run_id, idempotency_key=idempotency_key)
    return TransactionAssessmentResponse.from_domain(result)


@router.post(
    "/candidates/{candidate_id}/review",
    response_model=TransactionAssessmentResponse,
)
async def review_candidate(
    candidate_id: str,
    payload: TransactionReviewRequest,
    context: TrustedTenantContextDependency,
    service: TransactionAnalysisDependency,
    idempotency_key: str = Header(..., min_length=8, max_length=256),
) -> TransactionAssessmentResponse:
    result = await service.review(
        context,
        candidate_id=candidate_id,
        decision=payload.decision,
        expected_revision=payload.expected_revision,
        idempotency_key=idempotency_key,
    )
    return TransactionAssessmentResponse.from_domain(result)
