"""本地只读证据诊断；不创建任务、不访问模型或修改审核事实。"""

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import create_engine, text

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_evaluation_jobs import (
    SQLAlchemyEvaluationJobRepository,
)


def audit(engine, tenant_id, job_id):
    with engine.connect() as connection:
        rows = connection.execute(text(
            "select operation,outcome,count(*) as events,max(attempt_number) as max_attempt "
            "from model_call_events where tenant_id=:tenant and source_id=:job "
            "group by operation,outcome order by operation,outcome"
        ), {"tenant": tenant_id, "job": job_id}).mappings()
        return [dict(row) for row in rows]


async def diagnose(args):
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    container = build_container(settings)
    try:
        jobs = SQLAlchemyEvaluationJobRepository(engine)
        job = await jobs.get_job(args.tenant_id, args.job_id)
        if job is None or job.evidence_class != "memory_benefit":
            raise ResourceConflictError("Offline benefit Job is unavailable")
        before = audit(engine, args.tenant_id, args.job_id)
        document_ids = await jobs.get_memory_benefit_documents(args.tenant_id, args.job_id)
        documents = [await container.business_repository.get_document(key, args.tenant_id)
                     for key in document_ids]
        if not documents or any(item is None for item in documents):
            raise ResourceConflictError("Offline source documents are unavailable")
        with engine.connect() as connection:
            rows = connection.execute(text(
                "select p.example_id from example_index_projections p "
                "join index_versions i on i.index_version_id=p.index_version_id "
                "and i.tenant_id=p.tenant_id "
                "where p.tenant_id=:tenant and i.version=:version and p.status='indexed' "
                "order by p.example_id limit 13"
            ), {"tenant": args.tenant_id, "version": job.index_version}).scalars().all()
        if len(rows) > 12:
            raise ResourceConflictError("Offline source audit exceeds pattern bound")
        approved = set(await container.memory_admission_repository.filter_approved_example_ids(
            args.tenant_id, tuple(rows),
        ))
        examples = await container.reviewed_example_repository.get_eligible_by_ids(
            args.tenant_id, job.schema_version, tuple(key for key in rows if key in approved),
        )
        source = CurrentEvidencePatternSource(
            container.business_repository, container.business_repository,
            container.field_semantic_catalog, output_schema=InvoiceExtraction,
        )
        patterns = {}
        for example in examples:
            pattern = await source.resolve_pattern(example)
            if pattern is not None:
                patterns[example.example_id] = pattern
        batch = container.memory_benefit_batch
        if batch is None:
            raise ResourceConflictError("Offline runtime policies are unavailable")
        policies = batch._evaluator.checkpoint_model_versions()
        versions = {key: getattr(job, key) for key in (
            "schema_version", "catalog_version", "index_version", "model_version",
            "prompt_version",
        )}
        reports = []
        for document in documents:
            try:
                reports.append(await container.evaluation_evidence_diagnostics.diagnose(
                    tenant_id=args.tenant_id, document=document, job_id=args.job_id,
                    versions=versions, policies=policies, patterns=patterns,
                    excluded_document_ids=document_ids,
                    excluded_checksums=tuple(item.checksum for item in documents),
                ))
            except ResourceConflictError as exc:
                codes = {
                    "Offline evaluation evidence is incomplete": "offline.evidence_missing",
                    "Offline baseline bindings changed": "offline.baseline_incompatible",
                    "Offline result bindings changed": "offline.result_incompatible",
                    "Offline extraction evidence is invalid": "offline.codec_invalid",
                }
                reports.append({"document_id": document.document_id,
                                "diagnostic_only": True, "status": "blocked",
                                "reason_code": codes.get(str(exc), "offline.artifact_invalid")})
        after = audit(engine, args.tenant_id, args.job_id)
        if before != after or await jobs.get_job(args.tenant_id, args.job_id) != job:
            raise ResourceConflictError("Job or model audit changed during offline diagnosis")
        return {
            "diagnostic_only": True, "job_id": args.job_id,
            "job_status": job.status.value, "index_version": job.index_version,
            "index_content_digest": job.index_content_digest,
            "indexed_patterns": len(rows), "currently_approved_patterns": len(approved),
            "currently_verified_patterns": len(patterns),
            "model_audit_before": before, "model_audit_after": after,
            "additional_remote_sends": 0, "documents": reports,
            "formal_acceptance": "not_evaluated",
        }
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True, help="授权本地操作员的租户范围")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--output", type=Path, help="仅创建新的脱敏诊断文件，不覆盖现有报告")
    args = parser.parse_args()
    try:
        report = asyncio.run(diagnose(args))
    except Exception:
        raise SystemExit("offline.diagnosis_blocked") from None
    content = json.dumps(report, ensure_ascii=True, sort_keys=True, indent=2)
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            output.write(content + "\n")
    print(content)
