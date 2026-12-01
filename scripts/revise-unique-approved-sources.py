"""经真实认证仅提交已批准案例的唯一可靠来源选项，输出脱敏结果。"""

import asyncio
import json
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, select

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.domain.admission import MemoryAdmissionStatus
from invoice_intelligence.domain.governance import MemoryPermission
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import MemoryGovernanceAuditRow


async def main():
    token = sys.stdin.readline(16384).strip()
    if not token:
        raise RuntimeError("Authenticated token required")
    container = build_container()
    try:
        auth = await container.auth_context_provider.authenticate(token)
        context = container.authorization_policy.trusted_tenant_context(auth, trace_id=uuid4().hex)
        if not {MemoryPermission.READ, MemoryPermission.GOVERN} <= context.permissions:
            raise RuntimeError("Source governance permission required")

        async def deny_remote(*args, **kwargs):
            raise RuntimeError("Remote requests prohibited")

        if container.qwen_client is not None:
            container.qwen_client._execute = deny_remote
        service = container.memory_governance_service
        retry_ids = None
        if "--retry-report" in sys.argv:
            report = Path(sys.argv[sys.argv.index("--retry-report") + 1])
            retry_ids = {row["example_id"] for line in report.read_text(encoding="utf-8").splitlines()
                         if line.strip() and (row := json.loads(line)).get("action")
                         in {"submitted", "blocked_at_submission"}}
        if "--verify" in sys.argv:
            engine = create_engine(
                container.settings.resolved_business_database_url.get_secret_value(),
            )
            try:
                with engine.connect() as connection:
                    ids = list(connection.scalars(select(MemoryGovernanceAuditRow.resource_id)
                        .where(MemoryGovernanceAuditRow.tenant_id == context.tenant_id,
                               MemoryGovernanceAuditRow.action == "revise_source_evidence")
                        .order_by(MemoryGovernanceAuditRow.created_at.desc()).limit(16)))
            finally:
                engine.dispose()
            counts = Counter()
            for example_id in ids:
                after = await service.get_source_evidence(context, example_id)
                counts[after.status] += 1
                print(json.dumps({"example_id": example_id, "run_id": after.run_id,
                                  "status": after.status, "reasons": after.reason_codes,
                                  "revision_reference": after.revision_reference}), flush=True)
            print(json.dumps({"verified_counts": dict(counts)}))
            return
        rows = []
        ordered_cases = None
        offset = 0
        if "--revalidate" in sys.argv:
            ordered_cases = []
            discovery_cursor = None
            while True:
                page = await container.reviewed_example_repository.list_for_governance(
                    context.tenant_id, schema_version="5.0.0", field_path=None, label_type=None,
                    is_valid=True, limit=100, after_example_id=discovery_cursor,
                )
                if not page:
                    break
                ordered_cases.extend(page)
                discovery_cursor = page[-1].example_id
                if len(page) < 100:
                    break
            # 同Run连续处理，复用保存证据重评分，避免重复调用本地语义服务。
            ordered_cases.sort(key=lambda case: (case.run_id, case.example_id))
        cursor = None
        while True:
            cases = (ordered_cases[offset:offset + 100] if ordered_cases is not None else
                     await container.reviewed_example_repository.list_for_governance(
                context.tenant_id, schema_version="5.0.0", field_path=None, label_type=None,
                is_valid=True, limit=100, after_example_id=cursor,
            ))
            offset += len(cases)
            if not cases:
                break
            for case in cases:
                if retry_ids is not None and case.example_id not in retry_ids:
                    continue
                admission = await container.memory_admission_repository.get(
                    context.tenant_id, case.example_id,
                )
                if admission is None or admission.status is not MemoryAdmissionStatus.APPROVED:
                    continue
                row = {"example_id": case.example_id, "run_id": case.run_id,
                       "field_path": case.field_path}
                try:
                    summary = await service.get_source_evidence(context, case.example_id)
                    row.update(before=summary.status, reasons=summary.reason_codes)
                    if "--revalidate" in sys.argv and summary.status != "eligible":
                        row["before_reasons"] = summary.reason_codes
                        scope, _ = await service._source_evidence._revalidation._scope(case)
                        key = "unique-source-revalidation:" + sha256(json.dumps(
                            scope, sort_keys=True, default=str,
                        ).encode()).hexdigest()
                        summary = await service.revalidate_source_evidence(
                            context, case.example_id, idempotency_key=key,
                            expected_revision=admission.revision,
                            document_checksum=summary.document_checksum,
                            source_snapshot_checksum=summary.source_snapshot_checksum,
                        )
                        row.update(revalidated=summary.status, reasons=summary.reason_codes,
                                   qualification_reference=summary.qualification_reference)
                    if summary.status == "eligible":
                        row["action"] = "already_eligible"
                    else:
                        ids = (summary.revision_options or {}).get("evidence_ids", [])
                        options = [item for item in summary.observations
                                   if item.get("revision_eligible")
                                   and item.get("evidence_id") in ids]
                        if len(options) != 1:
                            row["action"] = "skipped_no_unique_observation"
                        else:
                            observation = options[0]
                            boxes = observation.get("review_ocr_boxes", [])
                            labels = [box for box in boxes if box.get("bounding_box")
                                      == observation.get("bounding_box")]
                            values = [box for box in boxes if box.get("reference_id")
                                      in observation.get("revision_value_references", [])]
                            if len(labels) != 1 or len(values) != 1:
                                row.update(action="skipped_no_unique_boxes",
                                           label_count=len(labels), value_count=len(values))
                            else:
                                request = {
                                    "expected_revision": admission.revision,
                                    "document_checksum": summary.document_checksum,
                                    "source_snapshot_checksum": summary.source_snapshot_checksum,
                                    "target_field_path": case.field_path,
                                    "evidence_id": observation["evidence_id"],
                                    "label_ocr_reference": labels[0]["reference_id"],
                                    "ocr_reference": values[0]["reference_id"], "reason": "1",
                                }
                                if not request["source_snapshot_checksum"]:
                                    row["action"] = "skipped_snapshot_missing"
                                else:
                                    key = "unique-source:" + sha256(json.dumps(
                                        {"example_id": case.example_id, **request,
                                         "validation_catalog_version": summary.validation_catalog_version,
                                         "revalidation_reference": summary.revalidation_reference}, sort_keys=True,
                                    ).encode()).hexdigest()
                                    after = await service.revise_source_evidence(
                                        context, case.example_id, idempotency_key=key, **request,
                                    )
                                    row.update(action="submitted", after=after.status,
                                               reasons=after.reason_codes,
                                               revision_reference=after.revision_reference)
                except Exception as error:
                    row.update(action="blocked_at_submission", error_type=type(error).__name__)
                    prefix = "Source evidence validation blocked: "
                    if str(error).startswith(prefix):
                        row["validation_reasons"] = str(error)[len(prefix):].split(",")
                rows.append(row)
                print(json.dumps(row, ensure_ascii=False), flush=True)
            cursor = cases[-1].example_id
            if len(cases) < 100:
                break
        print(json.dumps({"counts": dict(Counter(row["action"] for row in rows)),
                          "approved_total": len(rows)}, ensure_ascii=False))
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    asyncio.run(main())
