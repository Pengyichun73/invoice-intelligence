"""复核已批准来源并保存技术裁决；禁止新增识别或匹配调用。"""

import argparse
import asyncio
import json

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import create_engine, func, select

from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
from invoice_intelligence.domain.examples import ExampleLabelType, IndexVersion
from invoice_intelligence.domain.field_semantics import (
    FieldAliasStatus,
    FieldSemanticCatalogVersion,
    compact_field_label,
)
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.domain.temporal import parse_current_datetime
from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ModelCallEventRow


async def main(args):
    settings = get_settings()
    engine = create_engine(settings.resolved_business_database_url.get_secret_value())
    container = build_container(settings)

    def sends():
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            return connection.scalar(
                select(func.count())
                .select_from(ModelCallEventRow)
                .where(
                    ModelCallEventRow.tenant_id == args.tenant_id,
                )
            )

    before = sends()
    reports = []
    validator = container.reviewed_source_validation_service
    source = CurrentEvidencePatternSource(
        container.business_repository,
        container.business_repository,
        container.field_semantic_catalog,
        output_schema=InvoiceExtraction,
        reviewed_sources=validator,
        index_manifests=container.pattern_index_manifest_service,
    )
    try:
        examples = await container.reviewed_example_repository.list_for_governance(
            args.tenant_id,
            schema_version="4.0.0",
            field_path=None,
            label_type=None,
            is_valid=True,
            limit=100,
            after_example_id=None,
            run_id=args.run_id,
        )
        for example in examples:
            result = await container.business_repository.get_result(example.run_id, args.tenant_id)
            checksum = await source.document_checksum(example.tenant_id, example.document_id)
            if result is None or checksum is None:
                reports.append(
                    {
                        "example_id": example.example_id,
                        "field_path": example.field_path,
                        "verified": False,
                        "reasons": ["source_result_missing"],
                    }
                )
                continue
            all_links = result.payload.get("field_binding_evidence", [])
            links = [
                link
                for link in all_links
                if isinstance(link, dict)
                and (link.get("binding_decision") or {}).get("selected_canonical_field_path")
                == example.field_path
                and link.get("bounding_box") is not None
                and link.get("current_value_box") is not None
            ]
            if len(links) != 1:
                reports.append(
                    {
                        "example_id": example.example_id,
                        "field_path": example.field_path,
                        "verified": False,
                        "reasons": ["source_link_not_unique"],
                    }
                )
                continue
            fixed = await container.pattern_index_manifest_service.resolve(
                example.tenant_id, IndexVersion(args.index_version), example.schema_version,
                example.document_type,
            ) if args.index_version else None
            definitions = await container.field_semantic_catalog.list_definitions(
                example.tenant_id,
                document_type=example.document_type,
                catalog_version=FieldSemanticCatalogVersion(
                    fixed.version if fixed else example.catalog_version,
                ),
            )
            definition = next(
                d for d in definitions if d.canonical_field_path == example.field_path
            )
            approved = {
                compact_field_label(definition.display_name),
                *(
                    compact_field_label(a.alias_text)
                    for a in definition.aliases
                    if a.eligible_for_binding
                ),
            }
            expected = (
                example.model_value
                if example.label_type is ExampleLabelType.CONFIRMED_INCORRECT
                else example.reviewed_value
            )
            adapter = TypeAdapter(InvoiceExtraction.model_fields[example.field_path].annotation)
            normalized = adapter.validate_python(expected)

            def matches(value):
                if not isinstance(value, str) or normalized is None:
                    return False
                if example.field_path in AMOUNT_FIELDS:
                    return parse_amount(value) == normalized
                if example.field_path == "bookkeeping_datetime":
                    return (
                        parse_current_datetime(value) is not None
                        and parse_current_datetime(value) == normalized
                    )
                try:
                    parsed = adapter.validate_python(value)
                except ValidationError:
                    return False
                if example.field_path in PARTY_NAME_FIELDS:
                    return comparable_party_name(parsed) == comparable_party_name(normalized)
                return parsed == normalized

            validation = await validator.validate(
                example, links[0], all_links, checksum, approved, matches,
                validation_catalog_version=fixed.version if fixed else None,
                index_manifest_checksum=fixed.manifest_checksum if fixed else None,
            )
            pattern = await source.resolve_pattern(
                example,
                index_version=IndexVersion(args.index_version) if args.index_version else None,
            )
            alias_candidates = await container.field_alias_candidate_repository.list_for_governance(
                example.tenant_id,
                (FieldAliasStatus.PENDING,),
                schema_version=example.schema_version,
                document_type=example.document_type,
                canonical_field_path=example.field_path,
                limit=100,
            )
            related_aliases = [
                {
                    "candidate_id": candidate.candidate_id,
                    "revision": candidate.revision,
                    "alias_text": candidate.alias_text,
                    "field_path": candidate.canonical_field_path,
                }
                for candidate in alias_candidates
                if compact_field_label(candidate.alias_text)
                == compact_field_label(links[0]["observed_label"])
            ]
            reports.append(
                {
                    "example_id": example.example_id,
                    "field_path": example.field_path,
                    "verified": validation.verified,
                    "reasons": validation.reason_codes,
                    "validation_object": validation.artifact_reference,
                    "machine_association_verified": links[0].get("association_verified"),
                    "has_pattern": pattern is not None,
                    "pending_alias_candidates": related_aliases,
                }
            )
        after = sends()
        if after != before:
            raise RuntimeError("Remote send audit changed")
        print(
            json.dumps(
                {
                    "run_id": args.run_id,
                    "cases": reports,
                    "verified_sources": sum(r["verified"] for r in reports),
                    "valid_patterns": sum(r.get("has_pattern", False) for r in reports),
                    "new_remote_send_events": after - before,
                    "historical_results_written": False,
                },
                ensure_ascii=True,
            )
        )
    finally:
        await close_application_container(container)
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--index-version")
    try:
        asyncio.run(main(parser.parse_args()))
    except Exception as error:
        print(json.dumps({"blocked": type(error).__name__}))
        raise SystemExit(1) from None
