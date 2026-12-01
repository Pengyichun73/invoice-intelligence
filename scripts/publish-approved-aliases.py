"""通过现有服务准备统一目录并回放保存来源；不创建提取或批准治理对象。"""

import argparse
import asyncio
import importlib.util
import json
import subprocess
import sys
import traceback
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
TARGET_RUN = "run_59b7b6c5c54f4656b67600d882e81fb3"
TARGET_FIELD = "invoice_collection_type_desc"


async def execute(request):
    from invoice_intelligence.bootstrap import build_container, close_application_container
    from invoice_intelligence.config.settings import get_settings
    from invoice_intelligence.domain.admission import MemoryAdmissionStatus
    from invoice_intelligence.domain.examples import IndexVersion
    from invoice_intelligence.domain.field_semantics import FieldAliasStatus
    from invoice_intelligence.domain.governance import MemoryPermission

    container = build_container(get_settings())
    try:
        auth = await container.auth_context_provider.authenticate(request.pop("token"))
        context = container.authorization_policy.trusted_tenant_context(auth, trace_id=uuid4().hex)
        if context.tenant_id != "demo-tenant" or not {
            MemoryPermission.GOVERN_FIELD_ALIAS, MemoryPermission.REBUILD_INDEX,
        } <= context.permissions:
            raise RuntimeError("Trusted formal publication operator required")
        svc = container.memory_governance_service
        tenant = context.tenant_id
        schema = container.accuracy_publication_service._runtime_versions["schema_version"]
        if schema != "5.0.0":
            raise RuntimeError("Schema 5 publication required")
        if request["action"] == "prepare":
            candidates = await svc._field_alias_candidates.list_for_governance(
                tenant, (FieldAliasStatus.APPROVED,), schema_version=schema,
                document_type="InvoiceExtraction", canonical_field_path=None,
                limit=101, after_candidate_id=None,
            )
            if len(candidates) > 100:
                raise RuntimeError("Approved source pagination required")
            catalogs = await svc.list_field_catalog_versions(context)
            active = [v for v in catalogs if v.is_active and v.is_valid]
            if len(active) != 1:
                raise RuntimeError("Unique active catalog required")
            versions = tuple(sorted({active[0].catalog_version, *(
                x.promoted_catalog_version.value for x in candidates if x.promoted_catalog_version)}))
            preview = await svc.preview_field_catalog_merge(context, versions)
            if preview.conflicts:
                raise RuntimeError("Approved catalog merge conflicts")
            old = await container.field_semantic_projection_repository.get_active_version(tenant, schema)
            if old is None:
                raise RuntimeError("Active semantic model binding required")
            merge = await svc.merge_field_catalogs(
                context, versions, preview.digest, "合并已批准标签，保留现有上下文和评分门禁",
                f"approved-alias-publication:{preview.digest}",
            )
            version = f"semantics-{schema}-merged-{preview.digest[:16]}"
            await svc.register_field_semantic_index(
                context, index_version=version, schema_version=schema,
                catalog_version=merge.catalog_version, dense_model_version=old.dense_model_version.value,
                sparse_model_version=old.sparse_model_version.value if old.sparse_model_version else None,
            )
            execution = await svc.project_field_semantic_index(context, version, limit=32)
            digest = await container.field_semantic_index_projection_service.verified_index_digest(
                tenant, IndexVersion(version), catalog_version=merge.catalog_version, schema_version=schema)
            if not digest or execution.batch.failed:
                raise RuntimeError("Merged semantic index incomplete")
            return dict(
                binding=dict(tenant_id=tenant, schema_version=schema, catalog_version=merge.catalog_version,
                             semantic_index_version=version, semantic_checksum=digest),
                source_digest=preview.digest, source_versions=versions,
                approved_alias_count=preview.projected_alias_count,
                sources=[dict(candidate_id=x.candidate_id, field_path=x.canonical_field_path,
                              alias_text=x.alias_text, revision=x.revision,
                              context_anchor_count=len(x.context_anchors)) for x in candidates],
                old_catalog_version=old.catalog_version.value, old_semantic_index=old.index_version.value,
                activated=False, new_extraction_runs=0,
            )
        state = request["state"]
        if request["action"] == "validation":
            if not state.get("target") or not all(
                    x.get("final_field_gate", {}).get("passed") for x in state["target"]):
                raise RuntimeError("Target saved-evidence preflight required")
            gold_id = "360ae47a-99dc-514b-a8da-5005bf7afdbb"
            await container.memory_gold_service.verify_revision_source(
                context, gold_id, "1834ace1-3777-5d55-a925-c8a3530a4d90")
            gold = await container.memory_gold_service.frozen_detail(context, gold_id)
            document = await container.business_repository.get_document(gold_id, tenant)
            if (document is None or gold["document_checksum"] != document.checksum
                    or gold["versions"].get("schema_version") != schema
                    or not await svc._source_evidence._artifacts.verify_original_content(
                        document.storage_uri, document.checksum)):
                raise RuntimeError("Explicit frozen Gold source invalid")
            binding = {k: v for k, v in state["binding"].items() if k not in {"tenant_id", "schema_version"}}
            binding.update(index_version="catalog-only", manifest_checksum="catalog-only",
                           projection_checksum="catalog-only", validation_kind="catalog")
            pins = {**binding, "tenant_id": tenant,
                    "runtime_versions": container.accuracy_publication_service._runtime_versions}
            await container.accuracy_publication_service.verify_pins(tenant, pins, kind="catalog")
            return {**state, "gold_document_id": gold_id, "document_id": document.document_id,
                    "document_checksum": document.checksum, "validation_binding": binding,
                    "gold_checksum": gold["gold_checksum"]}
        if request["action"] == "issue":
            reference = await container.accuracy_publication_service.issue(
                context, run_id=state["run_id"], gold_document_id=state["gold_document_id"],
                targets=("is_seal",), kind="catalog", gold_service=container.memory_gold_service,
                validator=container.extraction_validator, codec=container.extraction_state_codec,
            )
            return {**state, "catalog_acceptance": reference}
        if request["action"] == "acceptance-report":
            from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
            from invoice_intelligence.domain.invoice import InvoiceExtraction
            from invoice_intelligence.domain.value_comparison import (
                PARTY_NAME_FIELDS,
                comparable_party_name,
            )

            service = container.accuracy_publication_service
            record = await service.require_record(tenant, state["catalog_acceptance"], "catalog")
            gold = await container.memory_gold_service.frozen_detail(context, state["gold_document_id"])
            fields = {}
            for stage in record["evidence_checksums"]:
                evidence = (await service._catalog_final_evidence(
                    tenant, state["run_id"], state["document_id"], record["binding"])
                    if stage == "final" else await service._artifacts.load_isolated_run_stage(
                        tenant, state["document_id"], state["run_id"], stage))
                result = container.extraction_state_codec.load(evidence["extraction"], InvoiceExtraction)
                values = result.invoice.model_dump(mode="json")
                decisions = container.extraction_validator.validate(result).field_decisions
                rows = []
                for decision in decisions:
                    field = decision.field_path
                    if field not in values:
                        continue
                    actual, expected = values[field], gold["fields"][field]["value"]
                    equal = actual == expected
                    if field in AMOUNT_FIELDS and actual is not None and expected is not None:
                        equal = parse_amount(str(actual)) == parse_amount(str(expected))
                    elif field in PARTY_NAME_FIELDS and isinstance(actual, str) and isinstance(expected, str):
                        equal = comparable_party_name(actual) == comparable_party_name(expected)
                    rows.append(dict(field_path=field, route=decision.route.value, matches_gold=equal))
                fields[stage] = rows
            run = await service._queries.get_run(state["run_id"], tenant)
            events = await container.model_call_recorder._repository.list_events(
                tenant, since=run.created_at - timedelta(minutes=1), until=datetime.now(UTC),
                source_type=None, source_id=None, run_id=state["run_id"], batch_id=None,
                operation=None, model_version=None, outcome=None, limit=200, offset=0)
            return {**state, "accuracy_fields": fields, "model_events": [
                dict(operation=e.operation, outcome=e.outcome, attempt_number=e.attempt_number,
                     call_number=e.call_number, execution_id=e.execution_id) for e in events]}
        if request["action"] == "publish":
            await svc.activate_field_semantic_index(
                context, state["binding"]["semantic_index_version"],
                acceptance_reference=state["catalog_acceptance"], reason="统一批准标签目录准确性验收通过",
                idempotency_key=f"approved-alias-activate:{state['source_digest']}",
            )
            return {**state, "activated": True}
        replay = svc._source_evidence._revalidation
        cases, cursor = [], None
        while True:
            page = await container.reviewed_example_repository.list_for_governance(
                tenant, schema_version=schema, field_path=None, label_type=None,
                is_valid=None, limit=100, after_example_id=cursor)
            if not page:
                break
            cases.extend(page)
            cursor = page[-1].example_id
        rows = []
        cases.sort(key=lambda example: (example.run_id != TARGET_RUN, example.example_id))
        retry_ids = {row["example_id"] for row in state.get("active_revalidation", [])
                     if row.get("replay_error_type")}
        for example in cases:
            if request.get("failed_only") and example.example_id not in retry_ids:
                continue
            if request["action"] == "inspect-target" and (
                example.example_id != request["example_id"] if request.get("example_id")
                else example.run_id != TARGET_RUN or example.field_path != TARGET_FIELD
            ):
                continue
            admission = await container.memory_admission_repository.get(tenant, example.example_id)
            if admission is None or admission.status is not MemoryAdmissionStatus.APPROVED:
                continue
            original = await svc._source_evidence._queries.get_result(example.run_id, tenant)
            row = dict(example_id=example.example_id, run_id=example.run_id, field_path=example.field_path)
            if request["action"] == "inspect-target":
                row["original_evidence_source"] = example.evidence_reference.evidence_source
            try:
                before = await svc._source_evidence.summarize(context, example)
                if request["action"] == "inspect-target":
                    saved = await replay.load(example)
                    if saved is None:
                        row["replay_error_code"] = "source.active_revalidation_missing"
                        roundtrip = container.extraction_state_codec.dump(
                            container.extraction_state_codec.load(original.payload, replay._schema))
                        row["roundtrip_changed_fields"] = [
                            k for k, value in original.payload.get("invoice", {}).items()
                            if roundtrip.get("invoice", {}).get(k) != value]
                        rows.append(row)
                        continue
                elif request["action"] == "revalidate":
                    from invoice_intelligence.application.services.source_evidence_resolution import (
                        source_snapshot_checksum,
                    )

                    scope, _ = await replay._scope(example)
                    await svc.revalidate_source_evidence(
                        context, example.example_id, expected_revision=admission.revision,
                        document_checksum=before.document_checksum,
                        source_snapshot_checksum=before.source_snapshot_checksum,
                        idempotency_key=f"source-structural-revalidate:v3:{source_snapshot_checksum(scope)}",
                    )
                    saved = await replay.load(example)
                else:
                    saved = await replay.preview_publication(context, example, state["binding"])
                if request["action"] == "revalidate":
                    after = await svc._source_evidence.summarize(context, example)
                    row.update(source_status=after.status, source_reasons=after.reason_codes)
                links = saved["result"].get("field_binding_evidence", [])
                if request["action"] == "inspect-target":
                    from invoice_intelligence.domain.field_semantics import compact_field_label

                    definition = await svc._source_evidence._pattern_source.approved_definition(example)
                    selected = next((x for x in links if x.get("evidence_id") == before.evidence_id), {})
                    contexts = {compact_field_label(x["text"]) for x in selected.get("context_observations", [])}
                    anchors = [x.text for x in definition.context_anchors if compact_field_label(x.text) in contexts]
                    candidates = [x for x in selected.get("association_candidates", [])
                                  if x.get("field_path") == example.field_path
                                  and x.get("value_box") == selected.get("current_value_box")
                                  and x.get("value_text") == selected.get("current_value_text")]
                    row["pattern_contract_counts"] = dict(
                        context_count=len(contexts), safe_anchor_count=len(anchors),
                        unique_safe_anchor_count=len(set(anchors)), selected_candidates=len(candidates),
                        relations=[x.get("relation") for x in candidates])
                row.update(before_status=before.status, before_reasons=before.reason_codes,
                           final_field_gate=saved["final_field_gate"],
                           artifact_reference=saved["artifact_reference"],
                           comparisons=[{k: x.get(k) for k in (
                               "canonical_field_path", "outcome", "unresolved_reasons", "conflicting_sources")}
                               for x in saved["result"].get("ocr_comparisons", [])
                               if x.get("canonical_field_path") == example.field_path],
                           observations=[{k: x.get(k) for k in (
                               "evidence_id", "observed_label", "bounding_box", "current_value_box",
                               "association_verified", "current_value_unique", "document_id",
                               "association_reason_codes", "binding_decision")}
                               for x in links if (
                                   x.get("binding_decision", {}).get("selected_canonical_field_path")
                                   == example.field_path or x.get("observed_label") == "采购方式"
                                   and example.field_path == TARGET_FIELD)],
                           original_observations=[{k: x.get(k) for k in (
                               "evidence_id", "observed_label", "bounding_box", "current_value_box",
                               "association_verified", "binding_decision")}
                               for x in original.payload.get("field_binding_evidence", [])
                               if x.get("binding_decision", {}).get("selected_canonical_field_path")
                               == example.field_path or x.get("observed_label") == "采购方式"
                               and example.field_path == TARGET_FIELD])
            except Exception as exc:
                allowed = {
                    "Source revalidation saved OCR missing": "source.saved_ocr_missing",
                    "Source revalidation saved result unavailable": "source.result_missing",
                    "Source revalidation requires an approved non-empty example": "source.null_or_invalid_example",
                    "Source publication replay index changed": "source.publication_index_changed",
                    "Source revalidation original checksum changed": "source.original_checksum_changed",
                    "Source revalidation cannot change current values": "source.current_values_changed",
                    "Source evidence snapshot changed": "source.snapshot_changed",
                    "Source revalidation catalog and semantic index differ": "source.catalog_index_mismatch",
                }
                row.update(replay_error_type=type(exc).__name__,
                           replay_error_code=allowed.get(str(exc), "source.replay_failed"))
            rows.append(row)
            if request["action"] == "revalidate":
                Path("/tmp/approved-alias-revalidation-progress.json").write_text(
                    json.dumps(rows, ensure_ascii=True), encoding="utf-8")
        result_key = "active_revalidation" if request["action"] == "revalidate" else "replay"
        if request.get("failed_only"):
            updated = {row["example_id"]: row for row in rows}
            rows = [updated.get(row["example_id"], row) for row in state["active_revalidation"]]
        return {**state, result_key: rows,
                f"{result_key}_counts": dict(Counter("gate_passed" if x.get("final_field_gate", {}).get("passed")
                                               else "blocked" for x in rows)),
                "target": [x for x in rows if x["run_id"] == TARGET_RUN and x["field_path"] == TARGET_FIELD]}
    finally:
        await close_application_container(container)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "replay", "validation", "submit", "status",
                                           "issue", "acceptance-report", "publish", "revalidate", "inspect-target"))
    parser.add_argument("--container", action="store_true")
    parser.add_argument("--example-id")
    parser.add_argument("--failed-only", action="store_true")
    parser.add_argument("--state", default=".data/run/approved-alias-publication-20261009.json")
    args = parser.parse_args()
    if args.container:
        try:
            result = asyncio.run(execute(json.load(sys.stdin)))
            print(json.dumps(result, ensure_ascii=True))
        except Exception as exc:
            print(json.dumps({"error_type": type(exc).__name__, "frames": [
                {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                for frame in traceback.extract_tb(exc.__traceback__)[-5:]]}))
            raise SystemExit(1) from None
        return
    spec = importlib.util.spec_from_file_location("auth_helpers", ROOT / "scripts/verify-acceptance-auth.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    token = helper.token_for("admin", (ROOT / "secrets/acceptance_admin_password.txt").read_text().strip())
    path = ROOT / args.state
    request = dict(action=args.action, token=token)
    if args.failed_only:
        if args.action != "revalidate":
            raise RuntimeError("Failed source compensation requires revalidation")
        request["failed_only"] = True
    if args.example_id:
        if args.action != "inspect-target":
            raise RuntimeError("Example filter is read-only")
        request["example_id"] = args.example_id
    if args.action != "prepare":
        request["state"] = json.loads(path.read_text(encoding="utf-8"))
    if args.action in {"submit", "status"}:
        import httpx

        state = request["state"]
        with httpx.Client(base_url="http://127.0.0.1:8200/api/v1", timeout=120,
                          headers={"Authorization": "Bearer " + token}) as client:
            if args.action == "submit":
                if state.get("run_id"):
                    raise RuntimeError("Publication already has its one validation Run")
                if not state.get("validation_binding"):
                    raise RuntimeError("Publication validation binding missing")
                response = client.post(f"/documents/{state['document_id']}/extract", headers={
                    "Idempotency-Key": f"approved-alias-validation:{state['source_digest']}"})
            else:
                response = client.get(f"/runs/{state['run_id']}")
            response.raise_for_status()
            run = response.json()
        if args.action == "submit":
            state.update(run_id=run["run_id"], new_extraction_runs=1)
            path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({k: run.get(k) for k in ("run_id", "status")}))
        return
    subprocess.run(["docker", "cp", str(Path(__file__)),
                    "invoice-intelligence-api-1:/tmp/publish-approved-aliases.py"], check=True, capture_output=True)
    operation = subprocess.run(
        ["docker", "exec", "-i", "invoice-intelligence-api-1", "python",
         "/tmp/publish-approved-aliases.py", args.action, "--container"],
        input=json.dumps(request), capture_output=True, text=True, encoding="utf-8")
    if operation.returncode:
        raise RuntimeError(f"Controlled publication failed: {operation.stdout[-200:]}")
    result = json.loads(operation.stdout)
    if args.action == "inspect-target":
        print(json.dumps(result["replay"], ensure_ascii=True))
        return
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.action == "validation":
        overlay = {"services": {name: {"environment": {
            "INVOICE_INTELLIGENCE_MEMORY_ACCURACY_VALIDATION_BINDINGS": json.dumps({
                "demo-tenant": result["validation_binding"]})}}
            for name in ("api", "extraction-worker")}}
        (ROOT / ".data/run/approved-alias-validation.compose.json").write_text(
            json.dumps(overlay, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in (
        "binding", "approved_alias_count", "activated", "replay_counts", "new_extraction_runs") if k in result}))


if __name__ == "__main__":
    main()
