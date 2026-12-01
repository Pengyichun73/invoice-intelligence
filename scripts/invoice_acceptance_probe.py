"""在 API 容器内运行的认证只读探针；输出由主脚本直接接收，不保存业务正文。"""

import asyncio
import json
import sys
from collections import Counter

import httpx
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import create_engine, select

from invoice_intelligence.application.services.authorization import Permission
from invoice_intelligence.bootstrap import (
    build_container,
    close_application_container,
)
from invoice_intelligence.infrastructure.persistence import sqlalchemy_models as models


class AutomaticSnapshotUnavailable(ValueError):
    """缺少独立自动快照，不能使用人工修改后结果评分。"""


def require_automatic_snapshot(state, connection, tenant, run_id):
    """拒绝人工修正后的快照及尚未投影成案例的持久化审核事实。"""
    if any(
        state.get(key)
        for key in (
            "human_correction",
            "correction_events",
            "memory_recovery_id",
            "review_fact_persistence_failed",
        )
    ):
        raise AutomaticSnapshotUnavailable("AutomaticSnapshotUnavailable")
    run = models.ExtractionRunRow
    for table in (
        models.HumanCorrectionRow,
        models.CorrectionEventRow,
        models.MemoryReviewRecoveryRow,
    ):
        found = connection.execute(
            select(table.run_id)
            .join(run, table.run_id == run.run_id)
            .where(
                run.tenant_id == tenant,
                run.run_id == run_id,
            )
            .limit(1)
        ).first()
        if found is not None:
            raise AutomaticSnapshotUnavailable("AutomaticSnapshotUnavailable")
    review = models.ReviewTaskRow
    found = connection.execute(
        select(review.run_id)
        .where(
            review.tenant_id == tenant,
            review.run_id == run_id,
            (review.status == "submitted") | review.submitted_at.is_not(None),
        )
        .limit(1)
    ).first()
    if found is not None:
        raise AutomaticSnapshotUnavailable("AutomaticSnapshotUnavailable")


async def probe(request):
    container = build_container()
    try:
        identity = await container.auth_context_provider.authenticate(request["bearer_token"])
        container.authorization_policy.require(identity, Permission.EVALUATION_RUN)
        context = container.authorization_policy.trusted_tenant_context(identity, trace_id=None)
        tenant = context.tenant_id
        engine = create_engine(container.settings.resolved_business_database_url.get_secret_value())
        try:
            if request["action"] == "inventory":
                checksums = request["checksums"]
                if len(checksums) > 53 or any(
                    len(s) != 64 or any(c not in "0123456789abcdef" for c in s) for s in checksums
                ):
                    raise ValueError("Invalid bounded checksum inventory")
                with engine.connect() as connection:
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    documents = (
                        connection.execute(
                            select(models.DocumentRow).where(
                                models.DocumentRow.tenant_id == tenant,
                                models.DocumentRow.checksum.in_(checksums),
                            )
                        )
                        .mappings()
                        .all()
                    )
                    ids = [d["document_id"] for d in documents]
                    gold = (
                        connection.execute(
                            select(models.MemoryGoldCaseRow).where(
                                models.MemoryGoldCaseRow.tenant_id == tenant,
                                models.MemoryGoldCaseRow.document_id.in_(ids),
                            )
                        )
                        .mappings()
                        .all()
                    )
                    examples = (
                        connection.execute(
                            select(models.ReviewedExampleRow).where(
                                models.ReviewedExampleRow.tenant_id == tenant,
                                models.ReviewedExampleRow.document_id.in_(ids),
                                models.ReviewedExampleRow.is_reviewed.is_(True),
                                models.ReviewedExampleRow.is_valid.is_(True),
                            )
                        )
                        .mappings()
                        .all()
                    )
                by_id = {d["document_id"]: d for d in documents}
                sources = []
                for row in gold:
                    if row["status"] != "frozen":
                        continue
                    try:
                        if row["document_checksum"] != by_id[row["document_id"]]["checksum"]:
                            raise ValueError("Gold source checksum changed")
                        # 旧版以原版本读取，只转换验收参考，不改写或冒充新版冻结 Gold。
                        body = await container.memory_gold_service._objects.get(
                            tenant, row["gold_ref"], row["gold_checksum"]
                        )
                        payload = json.loads(body)
                        if payload.get("document_checksum") != row["document_checksum"]:
                            raise ValueError("Gold body checksum binding changed")
                        if payload.get("template_group") != row["template_group"] or any(
                            payload.get(name, "") != value
                            for name, value in row["versions_json"].items()
                        ):
                            raise ValueError("Gold source version binding changed")
                        if row["versions_json"]["schema_version"] == "5.0.0":
                            await container.memory_gold_service.frozen_detail(
                                context, row["document_id"]
                            )
                        sources.append(
                            {
                                "checksum": row["document_checksum"],
                                "id": f"gold:{row['document_id']}:{row['gold_checksum']}",
                                "kind": "human_gold"
                                if row["versions_json"]["schema_version"] == "5.0.0"
                                else "human_legacy_gold",
                                "schema_version": row["versions_json"]["schema_version"],
                                "template_group": row["template_group"],
                                "actor_id": row["adjudicator_id"],
                                "fields": payload["fields"],
                            }
                        )
                    except Exception as error:
                        sources.append(
                            {
                                "checksum": row["document_checksum"],
                                "id": f"gold:{row['document_id']}",
                                "kind": "unavailable_gold",
                                "fields": {},
                                "error_type": type(error).__name__,
                            }
                        )
                for row in examples:
                    value = row["reviewed_value_json"]
                    sources.append(
                        {
                            "checksum": by_id[row["document_id"]]["checksum"],
                            "id": f"review:{row['example_id']}:{row['source_event_id']}",
                            "kind": "human_review",
                            "label_type": row["label_type"],
                            "actor_id": row["reviewer_id"],
                            "schema_version": row["schema_version"],
                            "fields": {
                                row["field_path"].removeprefix("invoice."): {
                                    "state": "present" if value is not None else "unreadable",
                                    "value": value,
                                }
                            },
                        }
                    )
                return {
                    "tenant_id": tenant,
                    "actor_id": context.actor_id,
                    "documents": [
                        {
                            k: row[k]
                            for k in ("document_id", "checksum", "storage_status", "created_at")
                        }
                        for row in documents
                    ],
                    "sources": sources,
                }
            if request["action"] in {"pins", "preflight"}:
                overview = await container.catalog_publication_service.read_overview(context)
                reference = overview.get("release_reference")
                if request["action"] == "preflight":
                    if container.settings.ocr_enabled:
                        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
                            health = await client.get(
                                container.settings.ocr_base_url.rstrip("/") + "/openapi.json"
                            )
                            health.raise_for_status()
                            if container.settings.ocr_endpoint_path not in health.json().get(
                                "paths", {}
                            ):
                                raise ValueError("Configured OCR endpoint is not available")
                    if not reference or overview.get("release_status") != "consistent":
                        raise ValueError("Active publication is not consistent")
                    await container.accuracy_publication_service.require_record(
                        tenant,
                        reference,
                        "memory",
                        require_active=True,
                        allow_released_model_migration=True,
                    )
                names = (
                    "vision_provider",
                    "qwen_vision_model",
                    "qwen_chat_protocol",
                    "vision_prompt_version",
                    "field_label_matching_model",
                    "field_label_matching_prompt_version",
                    "controlled_text_review_mode",
                    "memory_pattern_mode",
                    "semantic_text_review_enabled",
                )
                return {
                    "tenant_id": tenant,
                    "schema_version": "5.0.0",
                    "runtime": {name: getattr(container.settings, name) for name in names},
                    "catalog": overview.get("active_catalog_version"),
                    "semantic_index": overview.get("active_index_version"),
                    "release_reference": reference,
                    "case_index": (overview.get("released_binding") or {}).get("index_version"),
                }
            if request["action"] == "run":
                run = await container.business_repository.get_run(request["run_id"], tenant)
                if run is None or run.identity.document_id != request["document_id"]:
                    raise ValueError("Run document binding changed")
                dsn = container.settings.resolved_postgres_checkpoint_dsn
                if dsn is None:
                    raise ValueError("Read-only checkpoint inspection requires PostgreSQL")
                # 不调用 setup，不创建或迁移 Checkpointer 表。
                async with AsyncPostgresSaver.from_conn_string(dsn.get_secret_value()) as saver:
                    saved = await saver.aget_tuple(
                        {"configurable": {"thread_id": run.identity.thread_id}}
                    )
                if saved is None:
                    raise ValueError("Run checkpoint not yet available")
                state = saved.checkpoint["channel_values"]
                if any(
                    state.get(key) != value
                    for key, value in {
                        "tenant_id": tenant,
                        "run_id": run.identity.run_id,
                        "document_id": run.identity.document_id,
                    }.items()
                ):
                    raise ValueError("Checkpoint identity mismatch")
                invoice = (state.get("extraction") or {}).get("invoice") or {}
                decisions = [
                    {"field_path": item.get("field_path"), "route": item.get("route")}
                    for item in state.get("field_decisions", [])
                ]
                with engine.connect() as connection:
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    require_automatic_snapshot(state, connection, tenant, run.identity.run_id)
                    table = models.ModelCallEventRow
                    calls = (
                        connection.execute(
                            select(table).where(
                                table.tenant_id == tenant,
                                table.run_id == run.identity.run_id,
                            )
                        )
                        .mappings()
                        .all()
                    )
                sent = [
                    r
                    for r in calls
                    if r["call_number"] > 0
                    and r["outcome"] not in {"reserved", "circuit_open", "budget_exhausted"}
                ]
                cost = [r["estimated_cost"] for r in sent if r["estimated_cost"] is not None]
                return {
                    "invoice": invoice,
                    "decisions": decisions,
                    "calls": {
                        "observed_send_attempts": len(sent),
                        "outcomes": dict(Counter(r["outcome"] for r in sent)),
                        "estimated_cost": sum(cost) if len(cost) == len(sent) and sent else None,
                    },
                }
            raise ValueError("Unknown read-only probe action")
        finally:
            engine.dispose()
    finally:
        await close_application_container(container)


async def main():
    try:
        result = await probe(json.loads(sys.stdin.read()))
        print(json.dumps({"ok": True, "data": result}, default=str, ensure_ascii=False))
    except Exception as error:
        print(json.dumps({"ok": False, "error_type": type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    asyncio.run(main())
