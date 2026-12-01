"""受控重校验批准来源并生成pending上下文修订，不调用远程识别。"""

import asyncio
import importlib.util
import json
import subprocess
import sys
import traceback
from collections import Counter
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


async def execute(token, one=False):
    from invoice_intelligence.bootstrap import build_container, close_application_container
    from invoice_intelligence.config.settings import get_settings
    from invoice_intelligence.domain.admission import MemoryAdmissionStatus
    from invoice_intelligence.domain.governance import MemoryPermission
    from invoice_intelligence.domain.invoice import InvoiceExtraction
    from invoice_intelligence.application.services.reviewed_source_validation import verify_current_structure
    from invoice_intelligence.application.services.source_evidence_resolution import (
        reviewed_value_matches, source_snapshot_checksum,
    )

    container = build_container(get_settings())
    try:
        auth = await container.auth_context_provider.authenticate(token)
        context = container.authorization_policy.trusted_tenant_context(auth, trace_id=uuid4().hex)
        if context.tenant_id != "demo-tenant" or not {
            MemoryPermission.GOVERN, MemoryPermission.GOVERN_FIELD_ALIAS,
        } <= context.permissions:
            raise RuntimeError("Trusted source governance operator required")
        service = container.memory_governance_service
        source = service._source_evidence
        examples = await container.reviewed_example_repository.list_for_governance(
            context.tenant_id, schema_version="5.0.0", field_path=None, label_type=None,
            is_valid=None, limit=200, after_example_id=None)
        rows, proposals = [], {}
        for example in examples:
            admission = await container.memory_admission_repository.get(context.tenant_id, example.example_id)
            if admission is None or admission.status is not MemoryAdmissionStatus.APPROVED:
                continue
            row = {"example_id": example.example_id, "run_id": example.run_id, "field_path": example.field_path}
            try:
                before = await source.summarize(context, example)
                scope, _ = await source._revalidation._scope(example)
                after = await service.revalidate_source_evidence(
                    context, example.example_id, expected_revision=admission.revision,
                    document_checksum=before.document_checksum,
                    source_snapshot_checksum=before.source_snapshot_checksum,
                    idempotency_key="structural-source-v3:" + source_snapshot_checksum(scope))
                saved = await source._revalidation.load(example)
                row.update(status=after.status, reason_codes=after.reason_codes,
                           evidence_id=after.evidence_id, qualification_reference=after.qualification_reference,
                           revalidation_reference=after.revalidation_reference,
                           final_field_gate=saved["final_field_gate"], diagnostics=after.diagnostics)
                if "reviewed_source.alias_context_missing" in after.reason_codes and saved["final_field_gate"]["passed"]:
                    result = container.extraction_state_codec.load(saved["result"], InvoiceExtraction)
                    evidence = next((item for item in result.field_binding_evidence if item.evidence_id == after.evidence_id), None)
                    definition = await source._pattern_source.approved_definition(example)
                    selected = next((item for item in saved["result"].get("field_binding_evidence", [])
                                     if item.get("evidence_id") == after.evidence_id), None)
                    observations, _ = await source._artifacts.load_saved_ocr(
                        example.tenant_id, example.document_id, created_before=example.created_at)
                    if (evidence is not None and selected is not None and not verify_current_structure(
                            selected, observations, example.field_path,
                            lambda value: reviewed_value_matches(example, value))):
                        for alias in definition.aliases:
                            if alias.normalized_alias != evidence.normalized_label:
                                continue
                            if alias.alias_id not in proposals:
                                candidate = await container.field_alias_learning_service.stage_context_revision(
                                    context, alias.alias_id, evidence)
                                proposals[alias.alias_id] = {
                                    "candidate_id": candidate.candidate_id, "status": candidate.status.value,
                                    "revision": candidate.revision, "field_path": candidate.canonical_field_path,
                                    "alias_text": candidate.alias_text, "source_alias_id": alias.alias_id,
                                    "source_catalog_version": alias.catalog_version.value,
                                    "source_run_id": example.run_id, "source_evidence_id": evidence.evidence_id,
                                    "old_anchor_count": len(alias.context_anchors),
                                    "new_anchor_count": len(candidate.context_anchors),
                                }
                            row["context_revision_candidate_id"] = proposals[alias.alias_id]["candidate_id"]
                            proposal = proposals[alias.alias_id]
                            payload = {
                                "version": "source-context-proposal-v1", "tenant_id": context.tenant_id,
                                "actor_id": context.actor_id, "candidate_id": proposal["candidate_id"],
                                "source_alias_id": alias.alias_id, "source_catalog_version": alias.catalog_version.value,
                                "run_id": example.run_id, "document_id": example.document_id,
                                "document_checksum": after.document_checksum,
                                "evidence_id": evidence.evidence_id,
                                "source_snapshot_checksum": after.source_snapshot_checksum,
                                "revalidation_reference": after.revalidation_reference,
                                "policy_version": "field-alias-context-revision-v1",
                            }
                            row["context_proposal_reference"] = await source._artifacts.store_reviewed_source_validation(
                                context.tenant_id, example.document_id, source_snapshot_checksum(payload), payload)
            except Exception as exc:
                row.update(status="execution_error", error_type=type(exc).__name__,
                           error_frames=[{"file": Path(frame.filename).name, "line": frame.lineno,
                                          "function": frame.name}
                                         for frame in traceback.extract_tb(exc.__traceback__)[-6:]],
                           cause_type=type(exc.__cause__).__name__ if exc.__cause__ else None)
            rows.append(row)
            if one:
                break
        return {"tenant_id": context.tenant_id, "items": rows,
                "counts": dict(Counter(row["status"] for row in rows)),
                "pending_context_revisions": list(proposals.values()),
                "new_extraction_runs": 0, "remote_recognition_requests": 0}
    finally:
        await close_application_container(container)


if __name__ == "__main__":
    if "--container" in sys.argv:
        print(json.dumps(asyncio.run(execute(json.load(sys.stdin)["token"], "--one" in sys.argv)), ensure_ascii=True))
    else:
        spec = importlib.util.spec_from_file_location("auth_helpers", ROOT / "scripts/verify-acceptance-auth.py")
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        token = helper.token_for("admin", (ROOT / "secrets/acceptance_admin_password.txt").read_text().strip())
        subprocess.run(["docker", "cp", str(Path(__file__)),
                        "invoice-intelligence-api-1:/tmp/revalidate-structural-sources.py"], check=True, capture_output=True)
        operation = subprocess.run(["docker", "exec", "-i", "invoice-intelligence-api-1", "python",
                                    "/tmp/revalidate-structural-sources.py", "--container",
                                    *(["--one"] if "--one" in sys.argv else [])],
                                   input=json.dumps({"token": token}), capture_output=True, text=True, encoding="utf-8")
        if operation.returncode:
            raise RuntimeError("Controlled source revalidation failed")
        result = json.loads(operation.stdout)
        if "--one" in sys.argv:
            print(json.dumps(result, ensure_ascii=True))
            sys.exit(0)
        destination = ROOT / ".data/run/structural-source-revalidation-20261009.json"
        destination.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"counts": result["counts"], "pending_revision_count": len(result["pending_context_revisions"])}))
