"""无IO的失败回路也必须受尝试预算及协作取消约束。"""

import subprocess
import sys

import pytest

from invoice_intelligence.code_harness.application.services.repository_inspection import (
    RepositoryInspectionService,
)
from invoice_intelligence.code_harness.domain.errors import HarnessErrorCode
from invoice_intelligence.code_harness.domain.execution import ExecutionBudget, HarnessTaskStatus
from invoice_intelligence.code_harness.domain.versions import ExecutionVersionBinding
from invoice_intelligence.code_harness.workflow.service import (
    HarnessWorkflowDependencies,
    HarnessWorkflowService,
)
from invoice_intelligence.code_harness.workflow.state import HarnessStage, HarnessState


@pytest.mark.asyncio
async def test_missing_snapshot_repair_stops_at_attempt_budget():
    versions = ExecutionVersionBinding(
        **{name: "synthetic" for name in ExecutionVersionBinding.__dataclass_fields__}
    )
    state = HarnessState(
        "task",
        "tenant",
        None,
        "repo",
        "missing",
        1,
        versions,
        ExecutionBudget(max_attempts=1),
        1,
        HarnessStage.REPAIR_OR_FINISH,
        status=HarnessTaskStatus.REPAIR_PENDING,
        error_code=HarnessErrorCode.SNAPSHOT_NOT_FOUND,
    )
    workflow = HarnessWorkflowService(
        HarnessWorkflowDependencies(repository_inspection=RepositoryInspectionService(), sources={})
    )
    stopped = await workflow._repair_or_finish(state)
    assert stopped.status is HarnessTaskStatus.QUARANTINED
    assert stopped.error_code is HarnessErrorCode.BUDGET_EXHAUSTED
    assert stopped.stage is HarnessStage.REPAIR_OR_FINISH


def test_fixed_runner_yields_so_worker_timeout_can_cancel():
    # RED阶段使用外层子进程超时，避免缺陷把pytest本身挂住。
    program = """
import asyncio
from invoice_intelligence.code_harness.domain.execution import ExecutionBudget
from invoice_intelligence.code_harness.domain.versions import ExecutionVersionBinding
from invoice_intelligence.code_harness.workflow.state import HarnessState,HarnessStage
from invoice_intelligence.code_harness.workflow.runner import HarnessRunner
names=ExecutionVersionBinding.__dataclass_fields__
versions=ExecutionVersionBinding(**{name:'synthetic' for name in names})
state=HarnessState('task','tenant',None,'repo',None,None,versions,
 ExecutionBudget(),1,HarnessStage.PREPARE_TASK)
async def transition(state):
 stage=HarnessStage.INSPECT_REPOSITORY
 return state.next(stage if state.stage is HarnessStage.PREPARE_TASK else HarnessStage.PREPARE_TASK)
async def main():
 try:
  runner=HarnessRunner({stage:transition for stage in HarnessStage})
  await asyncio.wait_for(runner.run(state),0.02)
 except TimeoutError:print('cancelled')
asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=2
    )
    assert result.returncode == 0 and result.stdout.strip() == "cancelled"
