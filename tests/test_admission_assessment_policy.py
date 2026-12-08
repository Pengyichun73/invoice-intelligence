"""新版转换准入保留历史策略，批准判断使用当前服务策略。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.memory_governance import MemoryGovernanceService
from invoice_intelligence.domain.admission import MemoryAssessmentSource, SignalVerdict
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext


@pytest.mark.asyncio
async def test_admission_detail_reports_current_approval_policy_without_rewriting_record():
    service = object.__new__(MemoryGovernanceService)
    service._admission_policy_version = "memory-admission-v1"
    admission = SimpleNamespace(example_id="example", policy_version="schema-copy-v1")
    service._require_admission = AsyncMock(return_value=admission)
    service._admission_item = AsyncMock(return_value=SimpleNamespace(admission=admission))
    service._admissions = SimpleNamespace(
        list_assessments=AsyncMock(return_value=()), list_decisions=AsyncMock(return_value=()),
    )
    service._conflicts = SimpleNamespace(list_open_for_example=AsyncMock(return_value=()))
    detail = await service.get_admission(
        TrustedTenantContext("tenant-a", "admin", frozenset({MemoryPermission.GOVERN})),
        "example",
    )
    assert detail.approval_policy_version == "memory-admission-v1"
    assert admission.policy_version == "schema-copy-v1"
    service._admissions.list_assessments.assert_awaited_once_with("tenant-a", "example")


def test_current_assessment_is_required_and_hard_failures_remain_blocking():
    from datetime import UTC, datetime

    service = object.__new__(MemoryGovernanceService)
    service._admission_policy_version = "memory-admission-v1"
    example = SimpleNamespace(is_reviewed=True, is_valid=True)
    assessment = SimpleNamespace(
        source=MemoryAssessmentSource.DETERMINISTIC, policy_version="schema-copy-v1",
        created_at=datetime.now(UTC), assessment_id="assessment", signals=(),
    )
    with pytest.raises(ResourceConflictError, match="current deterministic"):
        service._validate_human_approval(example, (assessment,), ())
    assessment.policy_version = "memory-admission-v1"
    service._validate_human_approval(example, (assessment,), ())
    assessment.signals = (SimpleNamespace(verdict=SignalVerdict.FAILED),)
    with pytest.raises(ResourceConflictError, match="cannot be overridden"):
        service._validate_human_approval(example, (assessment,), ())
