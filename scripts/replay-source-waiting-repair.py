"""三份保存证据的零模型回放；默认只读，显式参数才保存独立资格与审计。"""

import argparse
import asyncio
import json
from collections import Counter
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy import create_engine, func, select

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.governance import MemoryPermission, TrustedTenantContext
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow

RUNS = (
    "run_c123264aedb4435abae0b975243bf2f8",
    "run_50e8c60d06ac424c8569789cbfb51f7d",
    "run_d66b320bd8c4467b89cf3eb275cfbef4",
)
TENANT = "demo-tenant"


def checksum(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class ReadOnlyArtifacts:
    """派生写入只放内存，原对象与事实库保持只读。"""

    def __init__(self, delegate):
        self.delegate, self.saved = delegate, {}

    def __getattr__(self, name):
        return getattr(self.delegate, name)

    async def store_source_revalidation(self, tenant, document, key, payload):
        return self._store("revalidation", tenant, document, key, payload)

    async def store_reviewed_source_validation(self, tenant, document, key, payload):
        return self._store("validation", tenant, document, key, payload)

    def _store(self, kind, tenant, document, key, payload):
        reference = {"object_id": f"readonly:{kind}:{key}", "checksum": checksum(payload)}
        self.saved[kind, tenant, document, key] = deepcopy(
            {**payload, "artifact_reference": reference}
        )
        return reference

    async def load_source_revalidation(self, tenant, document, key):
        return self.saved.get(("revalidation", tenant, document, key))

    async def load_reviewed_source_validation(self, tenant, document, key):
        return self.saved.get(
            ("validation", tenant, document, key)
        ) or await self.delegate.load_reviewed_source_validation(tenant, document, key)


async def facts(container, cases):
    repo = container.reviewed_example_repository
    result = {}
    for run_id in RUNS:
        run = await container.business_repository.get_run(run_id, TENANT)
        saved = await container.business_repository.get_result(run_id, TENANT)
        if run is not None and saved is not None:
            recoveries = await container.business_repository.list_run_review_recoveries(
                TENANT, run_id, run.identity.document_id
            )
            result[run_id] = checksum([asdict(run), asdict(saved), [asdict(r) for r in recoveries]])
    result["admissions"] = checksum(
        [
            asdict(await container.memory_admission_repository.get(TENANT, case.example_id))
            for case in cases
        ]
    )
    result["examples"] = checksum([asdict(case) for case in cases])
    engine = create_engine(get_settings().resolved_business_database_url.get_secret_value())
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            result["recorded_send_count"] = connection.scalar(
                select(func.count())
                .select_from(ModelCallEventRow)
                .where(ModelCallEventRow.tenant_id == TENANT, ModelCallEventRow.run_id.in_(RUNS))
            )
    finally:
        engine.dispose()
    projections = []
    all_cases = await repo.list_for_governance(
        TENANT,
        schema_version="5.0.0",
        field_path=None,
        label_type=None,
        is_valid=None,
        limit=200,
        after_example_id=None,
    )
    for case in all_cases:
        rows = await repo.list_example_projections(
            TENANT,
            case.example_id,
            index_version=IndexVersion("case-5.0.0-demo-20261008-batch5-v1"),
            status=None,
            limit=100,
        )
        projections.extend(asdict(row) for row in rows)
    result["v1_projections"] = checksum(sorted(projections, key=checksum))
    artifacts = container.memory_governance_service._source_evidence._artifacts
    for stage in ("manifest", "ready"):
        saved = await artifacts.load_pattern_index_manifest(
            TENANT,
            "case-5.0.0-demo-20261008-batch5-v2",
            **({"stage": "ready"} if stage == "ready" else {}),
        )
        result["v2_" + stage] = saved[1] if saved else None
    return result


async def main(persist, only_run=None):
    container = build_container(get_settings())
    source = container.memory_governance_service._source_evidence
    context = TrustedTenantContext(
        TENANT, "source-repair-operator", frozenset({MemoryPermission.GOVERN})
    )
    try:
        cases = await container.reviewed_example_repository.list_for_governance(
            TENANT,
            schema_version="5.0.0",
            field_path=None,
            label_type=None,
            is_valid=None,
            limit=200,
            after_example_id=None,
        )
        cases = tuple(
            case
            for case in cases
            if case.run_id in RUNS and (only_run is None or case.run_id == only_run)
        )
        before = await facts(container, cases)
        if not persist:
            overlay = ReadOnlyArtifacts(source._artifacts)
            source._artifacts = source._validator._artifacts = source._revalidation._artifacts = (
                overlay
            )
        output = []
        for case in cases:
            admission = await container.memory_admission_repository.get(TENANT, case.example_id)
            summary = await source.summarize(context, case)
            request = dict(
                expected_revision=admission.revision,
                document_checksum=summary.document_checksum,
                source_snapshot_checksum=summary.source_snapshot_checksum,
            )
            try:
                if persist:
                    summary = await container.memory_governance_service.revalidate_source_evidence(
                        context,
                        case.example_id,
                        **request,
                        idempotency_key="source-repair:"
                        + checksum({"case": case.example_id, **request}),
                    )
                else:
                    summary = await source.revalidate(context, case, **request)
                record = (
                    await source._revalidation.load_precheck(case)
                    if summary.admission_gate and summary.admission_gate["stage"] == "pre_admission"
                    else await source._revalidation.load(case)
                )
                links = record["result"].get("field_binding_evidence", []) if record else []
                output.append(
                    dict(
                        example_id=case.example_id,
                        run_id=case.run_id,
                        field_path=case.field_path,
                        admission=admission.status.value,
                        status=summary.status,
                        reasons=list(summary.reason_codes),
                        revalidation_reference=summary.revalidation_reference,
                        source_precheck=summary.source_precheck,
                        revision_reference=summary.revision_reference,
                        revision_options=summary.revision_options,
                        candidates=[
                            {
                                key: link.get(key)
                                for key in (
                                    "evidence_id",
                                    "page_number",
                                    "bounding_box",
                                    "current_value_box",
                                    "association_verified",
                                    "current_value_unique",
                                    "binding_decision",
                                )
                            }
                            for link in links
                            if link.get("evidence_id")
                            in {
                                observation.get("evidence_id")
                                for observation in summary.observations
                            }
                        ],
                    )
                )
            except Exception as exc:
                output.append(
                    dict(
                        example_id=case.example_id,
                        run_id=case.run_id,
                        field_path=case.field_path,
                        status="operation_failed",
                        error_type=type(exc).__name__,
                    )
                )
        after = await facts(container, cases)
        active = await container.reviewed_example_repository.get_active_version(TENANT)
        view = (
            await container.memory_governance_service._get_index_view(TENANT, active)
            if active
            else None
        )
        print(
            json.dumps(
                dict(
                    created_at=datetime.now(UTC).isoformat(),
                    persist=persist,
                    counts=dict(Counter(row["status"] for row in output)),
                    items=output,
                    historical_facts_before=before,
                    historical_facts_after=after,
                    historical_facts_unchanged=before == after,
                    effective_memory_mode=view.effective_memory_mode if view else None,
                ),
                ensure_ascii=True,
                default=str,
            )
        )
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--persist-prechecks", action="store_true")
    parser.add_argument("--only-run", choices=RUNS)
    arguments = parser.parse_args()
    asyncio.run(main(arguments.persist_prechecks, arguments.only_run))
