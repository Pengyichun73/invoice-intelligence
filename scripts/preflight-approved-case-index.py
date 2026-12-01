"""只读检查已批准来源及旧索引摘要；不创建索引、不调用识别模型。"""

import asyncio
import json
from collections import Counter
from dataclasses import asdict
from hashlib import sha256

from sqlalchemy import create_engine, func, select

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import TrustedTenantContext
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow

TENANT = "demo-tenant"
OLD = ("case-5.0.0-demo-20261008-batch5-v1", "case-5.0.0-demo-20261008-batch5-v2")


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


async def main():
    container = build_container(get_settings())
    repo = container.reviewed_example_repository
    governance = container.memory_governance_service
    source = governance._source_evidence
    context = TrustedTenantContext(TENANT, "index-preflight-readonly", frozenset())
    try:
        cases, cursor = [], None
        while True:
            page = await repo.list_for_governance(
                TENANT,
                schema_version="5.0.0",
                field_path=None,
                label_type=None,
                is_valid=None,
                limit=100,
                after_example_id=cursor,
            )
            cases.extend(page)
            if len(page) < 100:
                break
            cursor = page[-1].example_id

        async def facts():
            admissions, reviews, runs, states, corrections = [], [], {}, {}, {}
            for case in cases:
                admission = await container.memory_admission_repository.get(TENANT, case.example_id)
                admissions.append(asdict(admission) if admission else None)
                reviews.append(asdict(case))
                if case.run_id not in runs:
                    saved = await container.business_repository.get_result(case.run_id, TENANT)
                    runs[case.run_id] = digest(asdict(saved) if saved else None)
                    histories = await container.business_repository.list_run_review_recoveries(
                        TENANT,
                        case.run_id,
                        case.document_id,
                    )
                    corrections[case.run_id] = digest([asdict(row) for row in histories])
                for version in OLD:
                    rows = await repo.list_example_projections(
                        TENANT,
                        case.example_id,
                        index_version=IndexVersion(version),
                        status=None,
                        limit=100,
                    )
                    states.setdefault(version, []).extend(asdict(row) for row in rows)
            artifacts = source._artifacts
            manifests = {}
            for version in OLD:
                for stage in ("definition", "ready"):
                    saved = await artifacts.load_pattern_index_manifest(
                        TENANT, version, stage=stage
                    )
                    manifests[f"{version}:{stage}"] = saved[1] if saved else None
            return {
                "admissions": digest(admissions),
                "examples": digest(reviews),
                "runs": digest(runs),
                "corrections": digest(corrections),
                "projections": {key: digest(value) for key, value in states.items()},
                "manifests": manifests,
            }

        before = await facts()
        old_report = await source._artifacts.load_index_source_report(TENANT, OLD[1])
        old_members = {
            item["example_id"]
            for item in (old_report or {}).get("items", [])
            if item.get("status") == "eligible"
        }
        rows = []
        for case in cases:
            admission = await container.memory_admission_repository.get(TENANT, case.example_id)
            if admission is None or admission.status is not MemoryAdmissionStatus.APPROVED:
                continue
            if not case.is_reviewed or not case.is_valid:
                rows.append(
                    {
                        "example_id": case.example_id,
                        "run_id": case.run_id,
                        "field_path": case.field_path,
                        "status": "excluded",
                        "reason_codes": ["source.reviewed_valid_required"],
                    }
                )
                continue
            summary = await source.summarize(context, case)
            rows.append(
                {
                    "example_id": case.example_id,
                    "run_id": case.run_id,
                    "field_path": case.field_path,
                    "status": summary.status,
                    "reason_codes": summary.reason_codes,
                    "catalog_version": summary.validation_catalog_version,
                    "source_snapshot_checksum": summary.source_snapshot_checksum,
                    "document_checksum": summary.document_checksum,
                }
            )
        eligible = {row["example_id"] for row in rows if row["status"] == "eligible"}
        catalogs = {row.get("catalog_version") for row in rows if row["status"] == "eligible"}
        after = await facts()
        new_manifests = {}
        for stage in ("definition", "ready"):
            saved = await source._artifacts.load_pattern_index_manifest(
                TENANT, "case-5.0.0-demo-20261013-batch-v1", stage=stage
            )
            new_manifests[stage] = (
                {"payload": saved[0], "checksum": saved[1]} if saved else None
            )
        active = await repo.get_active_version(TENANT)
        active_view = await governance._get_index_view(TENANT, active) if active else None
        engine = create_engine(get_settings().resolved_business_database_url.get_secret_value())
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                sends = connection.execute(
                    select(
                        ModelCallEventRow.provider,
                        func.count(),
                        func.max(ModelCallEventRow.occurred_at),
                    )
                    .where(ModelCallEventRow.tenant_id == TENANT)
                    .group_by(ModelCallEventRow.provider)
                ).all()
        finally:
            engine.dispose()
        print(
            json.dumps(
                {
                    "counts": dict(Counter(row["status"] for row in rows)),
                    "items": rows,
                    "old_member_count": len(old_members),
                    "new_eligible_ids": sorted(eligible - old_members),
                    "consistent_catalog": len(catalogs) == 1 and None not in catalogs,
                    "before": before,
                    "after": after,
                    "historical_facts_unchanged": before == after,
                    "new_index_manifests": new_manifests,
                    "effective_mode": active_view.effective_memory_mode
                    if active_view
                    else "shadow",
                    "recorded_sends": [
                        {"provider": row[0], "count": row[1], "last_at": row[2]} for row in sends
                    ],
                },
                ensure_ascii=True,
                default=str,
            )
        )
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    asyncio.run(main())
