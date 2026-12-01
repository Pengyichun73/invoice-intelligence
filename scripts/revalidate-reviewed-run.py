"""读取经认证的Bearer Token，受控重校验已保存审核事实；禁止远程模型调用。"""

import argparse
import asyncio
import json
import sys
from uuid import uuid4

from sqlalchemy import func, select

from invoice_intelligence.bootstrap import (
    build_container,
    build_reviewed_run_recovery_service,
    close_application_container,
    open_invoice_workflow_runner,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow


async def main(run_id: str, revision: int) -> None:
    token = sys.stdin.readline(16384).strip()
    if not token:
        raise RuntimeError("Authenticated bearer token required")
    container = build_container()
    try:
        if container.auth_context_provider is None:
            raise RuntimeError("Trusted authentication required")
        auth = await container.auth_context_provider.authenticate(token)
        context = container.authorization_policy.trusted_tenant_context(
            auth, trace_id=uuid4().hex,
        )

        async def deny_remote_calls(*args, **kwargs):
            raise RuntimeError("Remote calls prohibited during reviewed recovery")

        if container.qwen_client is not None:
            container.qwen_client._execute = deny_remote_calls
        # 审计数量仅比较目标Run，不输出原值、Token或远程响应。
        from sqlalchemy import create_engine
        engine = create_engine(container.settings.resolved_business_database_url.get_secret_value())
        try:
            count = select(func.count()).select_from(ModelCallEventRow).where(
                ModelCallEventRow.tenant_id == context.tenant_id,
                ModelCallEventRow.run_id == run_id,
            )
            with engine.connect() as connection:
                before = connection.scalar(count)
            async with open_invoice_workflow_runner(container) as runner:
                if runner is None:
                    raise RuntimeError("Workflow recovery unavailable")
                run = await container.business_repository.get_run(run_id, context.tenant_id)
                if run is None:
                    raise RuntimeError("Tenant Run unavailable")
                state = await runner.get_state(run.identity)
                recovery = await container.business_repository.get_memory_recovery(
                    context.tenant_id, state.get("memory_recovery_id", ""),
                )
                if recovery is not None:
                    current = state.get("extraction") or {}
                    saved = recovery.reviewed_result_payload
                    print(json.dumps({"snapshot_check": {
                        "identity_matches": recovery.identity == run.identity,
                        "actor_matches": recovery.review.reviewer_id == context.actor_id,
                        "review_fields": len(recovery.review.fields),
                        "correction_events": len(recovery.correction_events),
                        "changed_sections": sorted(key for key in set(current) | set(saved)
                                                   if current.get(key) != saved.get(key)),
                    }}))
                result = await build_reviewed_run_recovery_service(container, runner).revalidate(
                    context, run_id, expected_revision=revision,
                )
            with engine.connect() as connection:
                after = connection.scalar(count)
            if after != before:
                raise RuntimeError("Unexpected model audit change")
            print(json.dumps({**result, "new_model_events": after - before}))
        finally:
            engine.dispose()
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--revision", type=int, required=True)
    arguments = parser.parse_args()
    try:
        asyncio.run(main(arguments.run_id, arguments.revision))
    except Exception as error:
        safe_reasons = {
            "Review recovery durable facts missing",
            "Review recovery durable snapshot mismatch",
            "Review recovery task changed or has unresolved fields",
            "Review recovery has unresolved fields or document issues",
            "Review recovery operator permission required",
            "Review recovery Run unavailable",
            "Reviewed revalidation snapshot changed or has unresolved fields",
        }
        reason = str(error) if str(error) in safe_reasons else "controlled_recovery_rejected"
        print(json.dumps({"error_type": type(error).__name__, "reason": reason}), file=sys.stderr)
        raise SystemExit(1) from None
