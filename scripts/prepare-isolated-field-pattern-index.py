"""核验批准来源后投影隔离模式；默认只读，不激活任何索引。"""

import argparse
import asyncio
import json
from collections import Counter

from invoice_intelligence.application.services.field_patterns import CurrentEvidencePatternSource
from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.examples import IndexVersion
from invoice_intelligence.domain.invoice import InvoiceExtraction


async def prepare(args: argparse.Namespace) -> None:
    container = build_container(get_settings())
    try:
        repository = container.reviewed_example_repository
        service = container.example_index_projection_service
        if service is None:
            raise ValueError("Example projection is unavailable")
        source = CurrentEvidencePatternSource(
            container.business_repository, container.business_repository,
            container.field_semantic_catalog, output_schema=InvoiceExtraction,
            reviewed_sources=container.reviewed_source_validation_service,
            index_manifests=container.pattern_index_manifest_service,
        )
        version = IndexVersion(args.index_version)
        active = await repository.get_active_version(args.tenant)
        if active == version:
            raise ValueError("Isolated version must not be active")
        if args.validation_catalog:
            if not args.manifest_document:
                raise ValueError("Manifest parent document is required")
            if await source.document_checksum(args.tenant, args.manifest_document) is None:
                raise ValueError("Manifest document is unavailable")
            if args.write:
                record = (
                    await repository.get_index_governance(args.tenant, active) if active else None
                )
                if record is None:
                    raise ValueError("Source model bindings are unavailable")
                await service.register_index_version(
                    args.tenant, version, "4.0.0", record.dense_model_version,
                    record.sparse_model_version, record.rerank_model_version, record.prompt_version,
                    schedule_existing=False,
                )
                await container.pattern_index_manifest_service.register(
                    args.tenant, args.manifest_document, version, "4.0.0", "InvoiceExtraction",
                    args.validation_catalog,
                )
            fixed = await container.pattern_index_manifest_service.resolve(
                args.tenant, version, "4.0.0", "InvoiceExtraction",
            )
            if fixed is None or fixed.version != args.validation_catalog:
                raise ValueError("Fixed validation manifest is unavailable")
        excluded_checksums = set()
        for document_id in args.exclude_document:
            checksum = await source.document_checksum(args.tenant, document_id)
            if checksum is None:
                raise ValueError("Evaluation source is unavailable")
            excluded_checksums.add(checksum)
        reasons: Counter[str] = Counter()
        selected = {}
        for run_id in args.source_run:
            after = None
            while True:
                examples = await repository.list_for_governance(
                    args.tenant, schema_version="4.0.0", field_path=None, label_type=None,
                    is_valid=True, limit=100, after_example_id=after, run_id=run_id,
                )
                if not examples:
                    break
                approved = set(
                    await container.memory_admission_repository.filter_approved_example_ids(
                        args.tenant, tuple(item.example_id for item in examples),
                    )
                )
                for example in examples:
                    if args.field and example.field_path not in args.field:
                        reasons["outside_target_fields"] += 1
                        continue
                    if example.example_id not in approved:
                        reasons["not_approved"] += 1
                        continue
                    pattern = await source.resolve_pattern(example, index_version=version)
                    if pattern is None:
                        reasons["source_pattern_unverified"] += 1
                        continue
                    if (pattern.source_checksum in excluded_checksums
                            or pattern.source_document_id in args.exclude_document):
                        reasons["evaluation_source_excluded"] += 1
                        continue
                    selected[example.example_id] = example
                    reasons["verified_pattern"] += 1
                after = examples[-1].example_id
        if not selected:
            raise ValueError("No verified non-evaluation patterns")
        summary = {
            "index_version": args.index_version, "selected_count": len(selected),
            "field_counts": dict(Counter(item.field_path for item in selected.values())),
            "reason_counts": dict(reasons), "written": args.write, "activated": False,
        }
        if args.write:
            record = await repository.get_index_governance(args.tenant, active) if active else None
            if record is None:
                raise ValueError("Source model bindings are unavailable")
            if active == version:
                raise ValueError("Isolated version must not be active")
            await service.register_index_version(
                args.tenant, version, "4.0.0", record.dense_model_version,
                record.sparse_model_version, record.rerank_model_version, record.prompt_version,
                schedule_existing=False,
            )
            await repository.schedule(args.tenant, tuple(sorted(selected)), version)
            result = await service.project_pending(args.tenant, version, limit=len(selected))
            summary["projection"] = {
                "claimed": result.claimed, "indexed": result.indexed, "failed": result.failed,
            }
            if args.validation_catalog:
                summary["ready_checksum"] = await container.pattern_index_manifest_service.seal(
                    args.tenant, version, "4.0.0", "InvoiceExtraction",
                )
            if await repository.get_active_version(args.tenant) != active:
                raise ValueError("Active index changed during isolated preparation")
        print(json.dumps(summary, ensure_ascii=True, sort_keys=True))
    finally:
        await close_application_container(container)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--index-version", required=True)
    parser.add_argument("--source-run", action="append", required=True)
    parser.add_argument("--exclude-document", action="append", default=[])
    parser.add_argument("--validation-catalog")
    parser.add_argument("--manifest-document")
    parser.add_argument("--field", action="append", default=[])
    parser.add_argument("--write", action="store_true")
    asyncio.run(prepare(parser.parse_args()))


if __name__ == "__main__":
    main()
