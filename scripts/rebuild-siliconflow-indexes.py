"""只读预检或分批构建非活动硅基流动索引，禁止激活与覆盖旧版本。"""

import argparse
import asyncio
import json

from invoice_intelligence.bootstrap import build_container, close_application_container
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.examples import IndexVersion, ModelVersion, PromptVersion


async def rebuild(args: argparse.Namespace) -> dict:
    settings = get_settings()
    if (settings.embedding_provider != "siliconflow"
            or settings.reranking_provider != "siliconflow"):
        raise ValueError("Controlled rebuild requires SiliconFlow providers")
    if not 1 <= args.limit <= 64:
        raise ValueError("Projection batch limit must be between 1 and 64")
    field_index = IndexVersion(args.field_index)
    case_index = IndexVersion(args.case_index)
    if field_index == case_index:
        raise ValueError("Field and case index versions must differ")
    container = build_container(settings)
    try:
        repository = container.reviewed_example_repository
        fields = container.field_semantic_projection_repository
        field_service = container.field_semantic_index_projection_service
        case_service = container.example_index_projection_service
        if field_service is None or case_service is None:
            raise ValueError("Projection services are unavailable")
        active_case = await repository.get_active_version(args.tenant)
        active_field = await fields.get_active_version(args.tenant, settings.invoice_schema_version)
        if active_field is None or not active_field.is_valid:
            raise ValueError("A valid active field catalog is required")
        if active_case == case_index or active_field.index_version == field_index:
            raise ValueError("Target index must not be active")
        dense = ModelVersion(settings.siliconflow_embedding_model)
        rerank = ModelVersion(settings.siliconflow_rerank_model)
        sparse = active_field.sparse_model_version
        field_record = await fields.get_version(args.tenant, field_index)
        case_record = await repository.get_index_governance(args.tenant, case_index)
        if field_record is not None and (
            field_record.is_active or not field_record.is_valid
            or field_record.schema_version != settings.invoice_schema_version
            or field_record.catalog_version != active_field.catalog_version
            or field_record.dense_model_version != dense
            or field_record.sparse_model_version != sparse
        ):
            raise ValueError("Field target has an incompatible immutable binding")
        if case_record is not None and (
            case_record.is_active or not case_record.is_valid
            or case_record.schema_version != settings.invoice_schema_version
            or case_record.dense_model_version != dense
            or case_record.sparse_model_version != sparse
            or case_record.rerank_model_version != rerank
            or case_record.prompt_version != PromptVersion(settings.vision_prompt_version)
        ):
            raise ValueError("Case target has an incompatible immutable binding")
        report = {
            "written": args.write, "activated": False,
            "schema_version": settings.invoice_schema_version,
            "dense_model": dense.value, "rerank_model": rerank.value,
            "dimensions": settings.siliconflow_dimensions,
            "field_index": field_index.value, "case_index": case_index.value,
            "field_target_exists": field_record is not None,
            "case_target_exists": case_record is not None,
        }
        if args.write:
            if field_record is None:
                await field_service.register_index_version(
                    args.tenant, field_index, settings.invoice_schema_version,
                    active_field.catalog_version, dense, sparse,
                )
            if case_record is None:
                await case_service.register_index_version(
                    args.tenant, case_index, settings.invoice_schema_version,
                    dense, sparse, rerank, PromptVersion(settings.vision_prompt_version),
                )
            field_batch = await field_service.project_pending(
                args.tenant, field_index, limit=args.limit,
            )
            case_batch = await case_service.project_pending(
                args.tenant, case_index, limit=args.limit,
            )
            report["field_projection"] = {
                "claimed": field_batch.claimed, "indexed": field_batch.indexed,
                "failed": field_batch.failed,
            }
            report["case_projection"] = {
                "claimed": case_batch.claimed, "indexed": case_batch.indexed,
                "failed": case_batch.failed,
            }
            report["field_verified"] = (
                await field_service.verified_index_digest(args.tenant, field_index)
            ) is not None
            report["case_verified"] = await case_service.verify_index_version(
                args.tenant, case_index,
            )
        if (await repository.get_active_version(args.tenant) != active_case
                or await fields.get_active_version(
                    args.tenant, settings.invoice_schema_version,
                ) != active_field):
            raise ValueError("Active index changed during controlled preparation")
        return report
    finally:
        await close_application_container(container)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--field-index", required=True)
    parser.add_argument("--case-index", required=True)
    parser.add_argument("--limit", type=int, default=16)
    parser.add_argument("--write", action="store_true")
    try:
        report = asyncio.run(rebuild(parser.parse_args()))
    except Exception as error:
        print(json.dumps({"status": "blocked", "error_type": type(error).__name__}))
        raise SystemExit(1) from None
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
