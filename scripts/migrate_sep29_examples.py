"""Preview or atomically stage the two approved September 29 examples for Schema 4."""

import argparse
import asyncio
import hmac
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from invoice_intelligence.bootstrap import build_container
from invoice_intelligence.application.services.memory_quality_validation import (
    MemoryQualityValidationContext,
    OwnershipValidationFacts,
)
from invoice_intelligence.config.settings import Settings
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_examples import (
    SQLAlchemyExampleRepository,
)
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    ExampleFeedbackRow,
    ExampleSchemaMigrationRow,
    ExtractionRunRow,
    ExtractionResultRow,
    MemoryAdmissionDecisionRow,
    MemoryAdmissionRecordRow,
    ModelVersionRow,
    PromptVersionRow,
    ReviewedExampleRow,
)

TENANT = "demo-tenant"
SOURCE_RUN = "run_94c2ab7a57474a02801fef14fedae246"
EXPECTED_FIELDS = frozenset({"invoice_total_amount", "voucher_number"})
TARGET_SCHEMA = "4.0.0"
TARGET_CATALOG = "field-semantics-base-v4"
POLICY = "schema-v4-reviewed-example-migration-v1"


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str).encode("utf-8")


def source_payload(row: ReviewedExampleRow) -> dict[str, object]:
    return {column.name: getattr(row, column.name)
            for column in ReviewedExampleRow.__table__.columns}


def verify_objects(settings: Settings, session: Session, rows: list[ReviewedExampleRow]) -> None:
    documents = {row.document_id: session.get(DocumentRow, row.document_id) for row in rows}
    if settings.file_storage_backend == "s3":
        import boto3
        from botocore.config import Config

        secret = settings.object_storage_secret_key
        if secret is None and settings.object_storage_secret_key_file is not None:
            secret_value = settings.object_storage_secret_key_file.read_text(
                encoding="utf-8"
            ).strip()
        elif secret is not None:
            secret_value = secret.get_secret_value()
        else:
            raise RuntimeError("Object storage credentials are not configured")
        access = settings.object_storage_access_key
        if access is None:
            raise RuntimeError("Object storage credentials are not configured")
        client = boto3.client(
            "s3", endpoint_url=settings.object_storage_endpoint_url,
            region_name=settings.object_storage_region,
            aws_access_key_id=access.get_secret_value(), aws_secret_access_key=secret_value,
            verify=settings.object_storage_tls_verify,
            config=Config(connect_timeout=5, read_timeout=30, retries={"max_attempts": 2}),
        )
        for document in documents.values():
            parsed = urlsplit(document.storage_uri)
            if parsed.scheme != "s3" or not parsed.netloc or not parsed.path:
                raise RuntimeError("Original object reference is invalid")
            response = client.get_object(Bucket=parsed.netloc, Key=parsed.path.lstrip("/"))
            digest = sha256()
            while chunk := response["Body"].read(1024 * 1024):
                digest.update(chunk)
            if digest.hexdigest() != document.checksum:
                raise RuntimeError("Original object checksum changed")
    else:
        from invoice_intelligence.infrastructure.storage.local import LocalFileStorage

        storage = LocalFileStorage(settings.file_storage_root)
        for document in documents.values():
            content = asyncio.run(storage.read(document.storage_uri))
            if sha256(content).hexdigest() != document.checksum:
                raise RuntimeError("Original object checksum changed")


def preview(session: Session, repository: SQLAlchemyExampleRepository):
    day = datetime(2026, 9, 29, tzinfo=ZoneInfo("Asia/Shanghai"))
    end = datetime(2026, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    rows = session.scalars(select(ReviewedExampleRow).join(
        MemoryAdmissionRecordRow,
        MemoryAdmissionRecordRow.example_id == ReviewedExampleRow.example_id,
    ).where(
        ReviewedExampleRow.tenant_id == TENANT,
        ReviewedExampleRow.schema_version == "3.0.0",
        ReviewedExampleRow.created_at >= day,
        ReviewedExampleRow.created_at < end,
        ReviewedExampleRow.is_reviewed.is_(True),
        ReviewedExampleRow.is_valid.is_(True),
        MemoryAdmissionRecordRow.tenant_id == TENANT,
        MemoryAdmissionRecordRow.status == "approved",
    ).order_by(ReviewedExampleRow.example_id).with_for_update()).all()
    if len(rows) != 2 or {row.field_path for row in rows} != EXPECTED_FIELDS or any(
        row.run_id != SOURCE_RUN or row.label_type != "confirmed_correct"
        or row.source_event_id is not None for row in rows
    ):
        raise RuntimeError("Source selection does not match the two approved cases")
    snapshots = []
    for row in rows:
        run = session.get(ExtractionRunRow, row.run_id)
        document = session.get(DocumentRow, row.document_id)
        feedback = session.get(ExampleFeedbackRow, row.source_feedback_id)
        model = session.get(ModelVersionRow, row.model_version_id)
        prompt = session.get(PromptVersionRow, row.prompt_version_id)
        if (run is None or run.tenant_id != TENANT or run.document_id != row.document_id
            or run.status != "completed" or document is None or document.tenant_id != TENANT
            or document.storage_status != "available" or len(document.checksum) != 64
            or feedback is None or feedback.tenant_id != TENANT or model is None
            or model.tenant_id != TENANT or prompt is None or prompt.tenant_id != TENANT
            or row.evidence_reference_json.get("document_reference")
            != f"document:{row.document_id}"
            or row.evidence_reference_json.get("page_number") is not None
            and row.evidence_reference_json["page_number"] < 1):
            raise RuntimeError("Source ownership, evidence or object availability is invalid")
        TypeAdapter(InvoiceExtraction.model_fields[row.field_path].annotation).validate_python(
            row.reviewed_value_json
        )
        repository._example_from_record(row, model.version, prompt.version)
        snapshots.append({"example": source_payload(row), "feedback_id": feedback.feedback_id,
                          "document_checksum": document.checksum,
                          "admission_status": "approved"})
    return rows, snapshots


def write_snapshot(directory: Path, snapshots: list[dict[str, object]]) -> str:
    if not directory.is_dir() or directory.is_symlink():
        raise RuntimeError("A private existing snapshot directory is required")
    data = canonical(snapshots)
    digest = sha256(data).hexdigest()
    target = directory / f"schema-v4-sep29-{digest}.json"
    if not target.exists():
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
    elif sha256(target.read_bytes()).hexdigest() != digest:
        raise RuntimeError("Existing snapshot checksum differs")
    return digest


def stage(session: Session, repository: SQLAlchemyExampleRepository,
          rows: list[ReviewedExampleRow], snapshot_checksum: str, salt: str) -> list[str]:
    now = datetime.now(UTC)
    ids = []
    for row in rows:
        source_checksum = sha256(canonical(source_payload(row))).hexdigest()
        mapping = session.get(ExampleSchemaMigrationRow, (TENANT, row.example_id))
        if mapping is not None:
            if (mapping.source_checksum != source_checksum
                or mapping.snapshot_checksum != snapshot_checksum
                or mapping.target_schema_version != TARGET_SCHEMA):
                raise RuntimeError("Existing migration mapping differs from current source")
            target = session.get(ReviewedExampleRow, mapping.target_example_id)
            admission = session.get(MemoryAdmissionRecordRow, mapping.target_example_id)
            if target is None or admission is None or target.tenant_id != TENANT:
                raise RuntimeError("Existing migration mapping is incomplete")
            ids.append(mapping.target_example_id)
            continue
        model = session.get(ModelVersionRow, row.model_version_id)
        prompt = session.get(PromptVersionRow, row.prompt_version_id)
        source = repository._example_from_record(row, model.version, prompt.version)
        candidate = replace(source, schema_version=TARGET_SCHEMA,
                            catalog_version=TARGET_CATALOG, created_at=now,
                            last_seen_at=now, occurrence_count=1)
        semantic = repository._semantic_payload(candidate)
        tenant_salt = hmac.new(salt.encode(), TENANT.encode(), sha256).digest()
        fingerprint = hmac.new(
            tenant_salt, repository._canonical(semantic).encode(), sha256
        ).hexdigest()
        target_id = sha256(f"reviewed-example\0{fingerprint}".encode()).hexdigest()
        feedback_id = sha256(canonical({
            "migration": POLICY, "source_feedback_id": row.source_feedback_id,
            "schema_version": TARGET_SCHEMA,
        })).hexdigest()
        candidate = replace(candidate, example_id=target_id, source_feedback_id=feedback_id,
                            fingerprint=fingerprint)
        repository._validate_example_ownership(session, candidate)
        replay = repository._example_replay_key(candidate)
        if session.get(ReviewedExampleRow, target_id) is not None:
            raise RuntimeError("Target fingerprint already belongs to another source")
        persisted_feedback_id, _ = repository._ensure_feedback(
            session, candidate, replay, row.model_version_id, row.prompt_version_id,
        )
        if persisted_feedback_id != feedback_id:
            raise RuntimeError("Target feedback is bound to another source")
        session.add(ReviewedExampleRow(
            example_id=target_id, tenant_id=TENANT, replay_key=replay,
            semantic_fingerprint=fingerprint, source_feedback_id=feedback_id,
            source_event_id=None, document_id=row.document_id, run_id=row.run_id,
            document_type=row.document_type, field_path=row.field_path,
            schema_version=TARGET_SCHEMA, catalog_version=TARGET_CATALOG,
            model_version_id=row.model_version_id, prompt_version_id=row.prompt_version_id,
            label_type=row.label_type, model_value_json=row.model_value_json,
            reviewed_value_json=row.reviewed_value_json,
            correction_reason=row.correction_reason, vendor_fingerprint=row.vendor_fingerprint,
            template_fingerprint=row.template_fingerprint,
            evidence_reference_json=row.evidence_reference_json, reviewer_id=row.reviewer_id,
            is_reviewed=True, is_valid=True, invalidated_reason=None,
            occurrence_count=1, created_at=now, updated_at=now, last_seen_at=now,
            invalidated_at=None,
        ))
        session.flush()
        decision_id = sha256(f"migration-pending\0{target_id}".encode()).hexdigest()
        session.add(MemoryAdmissionDecisionRow(
            decision_id=decision_id, tenant_id=TENANT, example_id=target_id,
            previous_status=None, status="pending", authority="deterministic_policy",
            decided_by="service:schema-v4-migration", reason="Requires new Schema approval",
            reason_codes_json=["schema_migration_requires_reapproval"],
            assessment_ids_json=[], conflict_ids_json=[], policy_version=POLICY,
            idempotency_key_hash=sha256(f"migration-admission\0{target_id}".encode()).hexdigest(),
            revision=1, decided_at=now,
        ))
        session.flush()
        session.add(MemoryAdmissionRecordRow(
            example_id=target_id, tenant_id=TENANT, schema_version=TARGET_SCHEMA,
            status="pending", current_decision_id=decision_id, policy_version=POLICY,
            revision=1, worker_id=None, lease_token=None, lease_expires_at=None,
            attempt_count=0, next_attempt_at=None, last_error_code=None,
            last_error_at=None, created_at=now, updated_at=now,
        ))
        session.flush()
        session.add(ExampleSchemaMigrationRow(
            tenant_id=TENANT, source_example_id=row.example_id, target_example_id=target_id,
            source_schema_version="3.0.0", target_schema_version=TARGET_SCHEMA,
            source_checksum=source_checksum, snapshot_checksum=snapshot_checksum,
            migrated_at=now,
        ))
        ids.append(target_id)
    session.flush()
    return ids


async def reassess(settings: Settings, target_ids: list[str]) -> list[dict[str, object]]:
    if settings.invoice_schema_version != TARGET_SCHEMA:
        raise RuntimeError("Active invoice Schema is not the migration target")
    container = build_container(settings)
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    results: list[dict[str, object]] = []
    for example_id in target_ids:
        example = await container.reviewed_example_repository.get_for_governance(
            TENANT, example_id
        )
        admission = await container.memory_admission_repository.get(TENANT, example_id)
        if (example is None or admission is None or example.schema_version != TARGET_SCHEMA
            or example.run_id != SOURCE_RUN or example.field_path not in EXPECTED_FIELDS
            or admission.status.value not in {"pending", "approved"}):
            raise RuntimeError("Migrated candidate is no longer eligible for reassessment")
        if admission.status.value == "approved":
            existing = await container.memory_admission_repository.list_assessments(
                TENANT, example_id
            )
            if not any(
                item.source.value == "deterministic"
                and item.policy_version == settings.memory_admission_policy_version
                for item in existing
            ):
                raise RuntimeError("Approved migration target lacks current deterministic evidence")
            results.append({"example_id": example_id, "status": "already_approved"})
            continue
        with Session(engine) as session:
            mapping = session.scalar(select(ExampleSchemaMigrationRow).where(
                ExampleSchemaMigrationRow.tenant_id == TENANT,
                ExampleSchemaMigrationRow.target_example_id == example_id,
            ))
            source = session.get(ReviewedExampleRow, mapping.source_example_id) if mapping else None
            run = session.get(ExtractionRunRow, example.run_id)
            document = session.get(DocumentRow, example.document_id)
            stored = session.get(ExtractionResultRow, example.run_id)
            if (mapping is None or source is None or source.tenant_id != TENANT
                or source.schema_version != "3.0.0" or source.field_path != example.field_path
                or run is None or run.tenant_id != TENANT
                or run.document_id != example.document_id
                or document is None or document.tenant_id != TENANT
                or stored is None or stored.document_id != example.document_id):
                raise RuntimeError("Migration source or historical result scope is invalid")
            payload = stored.result_json
            invoice = payload.get("invoice")
            if not isinstance(invoice, dict) or set(invoice) != (
                set(InvoiceExtraction.model_fields) | {"attribute_2"}
            ):
                raise RuntimeError("Historical result is not the expected 3.0.0 Schema")
            current_payload = dict(payload)
            current_payload["invoice"] = {
                key: value for key, value in invoice.items() if key != "attribute_2"
            }
            for key, field_key in (
                ("field_evidence", "field_path"),
                ("anomalies", "field_path"),
                ("ocr_observations", "field_path"),
                ("ocr_comparisons", "canonical_field_path"),
            ):
                items = payload.get(key, [])
                if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                    raise RuntimeError("Historical result evidence has an invalid shape")
                current_payload[key] = [
                    item for item in items if item.get(field_key) != "attribute_2"
                ]
            ownership = OwnershipValidationFacts(
                trusted_tenant_id=TENANT, document_id=example.document_id,
                document_tenant_id=document.tenant_id, run_id=example.run_id,
                run_tenant_id=run.tenant_id, run_document_id=run.document_id,
            )
        result = container.extraction_state_codec.load(current_payload, InvoiceExtraction)
        validation = container.extraction_validator.validate(result)
        conflicts = await container.memory_conflict_repository.list_open_for_example(
            TENANT, example_id
        )
        support = await container.reviewed_example_repository.get_support_diversity(
            TENANT, example.fingerprint
        )
        assessment = container.memory_quality_validator.validate(MemoryQualityValidationContext(
            reviewed_example=example, ownership=ownership,
            page_quality=result.page_quality, ocr_observations=result.ocr_observations,
            field_validation_signals=tuple(
                signal for decision in validation.field_decisions
                for signal in decision.signals
            ),
            conflicts=conflicts, support_diversity=support,
        )).assessment
        saved = await container.memory_admission_repository.save_assessment(assessment)
        results.append({
            "example_id": example_id, "assessment_id": saved.assessment_id,
            "policy_version": saved.policy_version,
            "signal_count": len(saved.signals),
            "recommendation": saved.recommendation.value,
            "failed_codes": [
                signal.code for signal in saved.signals if signal.verdict.value == "failed"
            ],
        })
    engine.dispose()
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--snapshot-dir", type=Path)
    args = parser.parse_args()
    settings = Settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    repository = SQLAlchemyExampleRepository(engine)
    with Session(engine) as session:
        rows, snapshots = preview(session, repository)
        verify_objects(settings, session, rows)
        digest = sha256(canonical(snapshots)).hexdigest()
        print(json.dumps({
            "source_count": len(rows), "source_example_ids": [row.example_id for row in rows],
            "snapshot_checksum": digest, "mode": "apply" if args.apply else "preview",
        }))
        if not args.apply:
            session.rollback()
            return
        if args.snapshot_dir is None:
            raise RuntimeError("--apply requires --snapshot-dir")
        saved = write_snapshot(args.snapshot_dir, snapshots)
        ids = stage(session, repository, rows, saved,
                    settings.reviewed_example_fingerprint_salt.get_secret_value())
        session.commit()
        statuses = [session.get(MemoryAdmissionRecordRow, example_id).status for example_id in ids]
        print(json.dumps({"target_count": len(ids), "target_example_ids": ids,
                          "admission_statuses": statuses, "snapshot_checksum": saved}))
    print(json.dumps({"deterministic_assessments": asyncio.run(reassess(settings, ids))}))


if __name__ == "__main__":
    main()
