"""将新提取的空值占位转为业务 null，保留视觉原文和人工审核事实。"""

from collections.abc import Mapping
from dataclasses import replace
from typing import TypeVar, cast, get_args

from pydantic import BaseModel

from invoice_intelligence.domain.extraction import EvidenceSource, ExtractionResult
from invoice_intelligence.domain.null_semantics import NULL_SEMANTICS_VERSION, is_null_literal

InvoiceT = TypeVar("InvoiceT")


def normalize_nullable_values(
    schema: type[BaseModel],
    values: Mapping[str, object],
    *,
    protected_fields: frozenset[str] = frozenset(),
) -> tuple[dict[str, object], tuple[str, ...]]:
    paths = tuple(
        path
        for path, field in schema.model_fields.items()
        if path not in protected_fields
        and type(None) in get_args(field.annotation)
        and is_null_literal(values.get(path))
    )
    normalized = dict(values)
    normalized.update(dict.fromkeys(paths))
    return normalized, paths


def normalize_extraction_nulls[InvoiceT](
    result: ExtractionResult[InvoiceT],
) -> ExtractionResult[InvoiceT]:
    invoice = result.invoice
    if not isinstance(invoice, BaseModel):
        return result
    protected = frozenset(
        item.field_path.removeprefix("invoice.")
        for item in result.field_evidence
        if item.source is EvidenceSource.HUMAN_CORRECTION
    )
    values, paths = normalize_nullable_values(
        type(invoice),
        invoice.model_dump(mode="python"),
        protected_fields=protected,
    )
    if not paths:
        return result
    normalized = type(invoice).model_validate(values)
    return replace(
        result,
        invoice=cast(InvoiceT, normalized),
        field_evidence=tuple(
            replace(
                item,
                validation_signals=tuple(
                    dict.fromkeys((*item.validation_signals, NULL_SEMANTICS_VERSION))
                ),
            )
            if item.field_path.removeprefix("invoice.") in paths
            else item
            for item in result.field_evidence
        ),
    )
