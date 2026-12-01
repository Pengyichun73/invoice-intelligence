"""真实固定Harness编排及PG事实；模型固定两次补丁，沙箱为禁网只读容器。"""

import asyncio
import hashlib
from dataclasses import replace

from sqlalchemy import select
from sqlalchemy.orm import Session

from .controlplane_cases import engine_for


def harness_execution(s):
    from invoice_intelligence.code_harness.application.ports.sandbox import (
        SandboxExecutionResult,
        SandboxPolicy,
    )
    from invoice_intelligence.code_harness.application.services.repository_inspection import (
        RepositoryInspectionService,
    )
    from invoice_intelligence.code_harness.application.services.worker import (
        HarnessWorkerConfig,
        HarnessWorkerService,
    )
    from invoice_intelligence.code_harness.domain.patch_model import (
        PatchOperation,
        PatchOperationKind,
        PatchProposal,
    )
    from invoice_intelligence.code_harness.domain.repository import RepositorySource
    from invoice_intelligence.code_harness.infrastructure.indexing.snapshot_index import (
        SnapshotCodeIndex,
    )
    from invoice_intelligence.code_harness.infrastructure.parsing.grammar_registry import (
        GrammarRegistration,
        GrammarRegistry,
    )
    from invoice_intelligence.code_harness.infrastructure.parsing.python_ast import PythonAstParser
    from invoice_intelligence.code_harness.infrastructure.patching.structured_patch import (
        _apply_operations,
        _patch_checksum,
    )
    from invoice_intelligence.code_harness.infrastructure.persistence import (
        sqlalchemy_postmortems as postmortem_store,
    )
    from invoice_intelligence.code_harness.infrastructure.persistence.sqlalchemy_facts import (
        SQLAlchemyHarnessFactRepository,
    )
    from invoice_intelligence.code_harness.infrastructure.persistence.sqlalchemy_tasks import (
        SQLAlchemyHarnessTaskRepository,
    )
    from invoice_intelligence.code_harness.workflow.service import (
        HarnessWorkflowDependencies,
        HarnessWorkflowService,
    )
    from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
        CodeHarnessExecutionRow,
        CodeHarnessPostmortemSourceEventRow,
    )

    root = s.folder / "harness-repository"
    root.mkdir(exist_ok=True)
    original = b"def synthetic_value():\n    return 1\n"
    if (root / "calc.py").exists():
        assert (root / "calc.py").read_bytes() == original
    else:
        (root / "calc.py").write_bytes(original)
    engine = engine_for(s)

    class Model:
        async def generate_patch(self, request):
            if not request.failure_signature:
                assert request.context_refs
            value = 2 if request.failure_signature else 3
            content = f"def synthetic_value():\n    return {value}\n".encode()
            operation = PatchOperation(
                "calc.py",
                PatchOperationKind.REPLACE,
                0,
                len(original),
                content,
                hashlib.sha256(original).hexdigest(),
            )
            proposal = PatchProposal(
                "branch-" + str(value) + "-" + request.task_id[:12],
                request.snapshot.tenant_id,
                request.snapshot.repository_id,
                request.snapshot.snapshot_id,
                request.snapshot.revision,
                (operation,),
                "0" * 64,
                hashlib.sha256(request.task_id.encode() + content).hexdigest(),
            )
            return replace(proposal, patch_checksum_sha256=_patch_checksum(proposal))

    class Sandbox:
        async def execute(self, *, snapshot, patch, policy):
            assert policy.network_enabled is False and len(patch.operations) == 1
            assert patch.operations[0].path == "calc.py"
            payload = _apply_operations(operations=list(patch.operations), original=original)
            assert payload in {
                b"def synthetic_value():\n    return 2\n",
                b"def synthetic_value():\n    return 3\n",
            }
            destination = s.folder / ("harness-sandbox-" + patch.patch_id)
            destination.mkdir()
            (destination / "calc.py").write_bytes(payload)
            import subprocess

            result = await asyncio.to_thread(
                subprocess.run,
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--memory",
                    "128m",
                    "--cpus",
                    "0.5",
                    "--pids-limit",
                    "32",
                    "--mount",
                    f"type=bind,source={destination.resolve()},target=/sandbox,readonly",
                    "--entrypoint",
                    "python",
                    s.manifest["image"],
                    "-I",
                    "-B",
                    "-c",
                    "import runpy;"
                    "assert runpy.run_path('/sandbox/calc.py')['synthetic_value']()==2",
                ],
                capture_output=True,
                timeout=15,
            )
            return SandboxExecutionResult(
                result.returncode == 0,
                None if result.returncode == 0 else "hard_failure",
                () if result.returncode == 0 else ("synthetic fixed assertion failed",),
                hashlib.sha256(result.stdout).hexdigest(),
            )

    workflow = HarnessWorkflowService(
        HarnessWorkflowDependencies(
            repository_inspection=RepositoryInspectionService(),
            sources={
                ("synthetic-a", "synthetic_value"): RepositorySource(
                    "synthetic_value",
                    "synthetic-a",
                    str(root.resolve()),
                    "synthetic-v1",
                    "synthetic-v1",
                )
            },
            parser=PythonAstParser(
                GrammarRegistry(
                    (
                        GrammarRegistration(
                            "python", "stdlib", "synthetic-v1", "synthetic-v1", "synthetic-v1"
                        ),
                    )
                )
            ),
            local_code_index_factory=lambda snapshot, parsed, contents: SnapshotCodeIndex(
                snapshot=snapshot, parsed=parsed, contents=contents
            ),
            code_model=Model(),
            sandbox=Sandbox(),
            sandbox_policy=SandboxPolicy("synthetic-v1", 15, 10, 128 * 1024 * 1024, 1024 * 1024),
            facts=SQLAlchemyHarnessFactRepository(engine),
        )
    )

    async def execute():
        workers = [
            HarnessWorkerService(
                repository=SQLAlchemyHarnessTaskRepository(engine),
                workflow=workflow,
                config=HarnessWorkerConfig("branch-worker-" + str(i)),
                postmortems=postmortem_store.SQLAlchemyPostmortemRepository(engine),
            )
            for i in range(2)
        ]
        return await asyncio.gather(*(worker.execute_one() for worker in workers))

    try:
        tasks = []
        for _ in range(3):
            results = asyncio.run(execute())
            tasks = [
                task for task in results if task is not None and task.task_id == s.refs["harness"]
            ]
            if tasks:
                break
        assert len(tasks) == 1 and tasks[0].status.value == "succeeded", [
            task.status.value for task in tasks
        ]
        with Session(engine) as session:
            events = session.scalars(
                select(CodeHarnessPostmortemSourceEventRow).where(
                    CodeHarnessPostmortemSourceEventRow.source_task_id == tasks[0].task_id
                )
            ).all()
            assert len(events) == 1
            execution = session.get(CodeHarnessExecutionRow, events[0].source_execution_id)
            assert execution is not None and execution.status == "succeeded"
        assert (root / "calc.py").read_bytes() == original
        s.refs["harness_execution"] = tasks[0].task_id
    finally:
        engine.dispose()
