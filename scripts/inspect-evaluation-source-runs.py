"""核对评估checksum对应的原提取快照；只读技术摘要，不调用Provider。"""

import json

from sqlalchemy import create_engine, select

from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import (
    DocumentRow,
    ExtractionRunRow,
    MemoryReviewRecoveryRow,
)
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


def main() -> None:
    tenant = "demo-tenant"
    checksums = (
        "0d4152ac24086ad95c92ef7cab5d2c54b424e3b8e3e3515e47d9eb088706d4ce",
        "301917dabc36e07d2d3e4883fca9095248634d5e0167535afcc8b4aad2d2a84c",
        "f0405a53bdee0f736edb2f28e30b6151bb8d355fbc296f9ab9d5ef2247c3131a",
    )
    engine = create_engine(get_settings().resolved_business_database_url.get_secret_value())
    codec = PydanticExtractionStateCodec()
    reports = []
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            for checksum in checksums:
                rows = connection.execute(select(
                    ExtractionRunRow.run_id, ExtractionRunRow.document_id,
                    ExtractionRunRow.status, ExtractionRunRow.created_at,
                ).join(DocumentRow, DocumentRow.document_id == ExtractionRunRow.document_id)
                    .where(ExtractionRunRow.tenant_id == tenant, DocumentRow.tenant_id == tenant,
                           DocumentRow.checksum == checksum)
                    .order_by(ExtractionRunRow.created_at.desc()).limit(8)).mappings().all()
                for row in rows:
                    saved = connection.scalar(select(MemoryReviewRecoveryRow.original_result_json)
                        .where(MemoryReviewRecoveryRow.tenant_id == tenant,
                               MemoryReviewRecoveryRow.run_id == row["run_id"],
                               MemoryReviewRecoveryRow.document_id == row["document_id"])
                        .order_by(MemoryReviewRecoveryRow.created_at).limit(1))
                    snapshot = None
                    if saved is not None:
                        try:
                            original = codec.load(saved, InvoiceExtraction)
                            snapshot = {
                                "visual_fields": [
                                    item.field_path for item in original.field_evidence
                                    if item.source.value == "visual"
                                ],
                                "human_fields": [
                                    item.field_path for item in original.field_evidence
                                    if item.source.value == "human_correction"
                                ],
                                "ocr_count": len(original.raw_ocr_observations),
                            }
                        except (ValueError, TypeError, KeyError):
                            snapshot = {"invalid_contract": True}
                    reports.append({"checksum": checksum, "run_id": row["run_id"],
                                    "document_id": row["document_id"], "status": row["status"],
                                    "created_at": row["created_at"].isoformat(),
                                    "original_snapshot": snapshot})
        print(json.dumps({"diagnostic_only": True, "remote_sends": 0, "sources": reports}))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
