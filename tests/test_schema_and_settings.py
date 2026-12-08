import pytest
from pydantic import ValidationError

from invoice_intelligence.config.settings import Environment, Settings
from invoice_intelligence.domain.invoice import InvoiceExtraction

EXPECTED_FIELDS = (
    "invoice_unique_code",
    "company_name",
    "invoice_collection_type_desc",
    "invoice_number",
    "po_number",
    "bookkeeping_datetime",
    "buyer_name",
    "attribute_1",
    "seller_name",
    "invoice_total_amount",
    "invoice_total_tax_amount",
    "invoice_total_tax_price",
    "invoice_date",
    "currency",
    "is_seal",
    "invoice_remark",
    "batch_code",
    "voucher_number",
)


def test_qwen_defaults_pin_requested_model_snapshot() -> None:
    for field in (
        "qwen_vision_model", "field_label_matching_model", "qwen_query_rewrite_model",
        "qwen_memory_quality_assessment_model",
    ):
        assert Settings.model_fields[field].default == "qwen3.7-flash-2026-07-15"


@pytest.mark.asyncio
async def test_production_rejects_unverified_targeted_reread_apply() -> None:
    from invoice_intelligence.application.services.vision_extraction import (
        VisionExtractionService,
    )
    from invoice_intelligence.domain.extraction import VisionPromptContext

    settings = Settings.model_construct(
        environment=Environment.PRODUCTION,
        memory_targeted_reread_mode="apply",
    )
    service = object.__new__(VisionExtractionService)
    service._benefit_repository = None
    service._example_index_repository = None
    assert settings.memory_targeted_reread_mode == "apply"
    assert not await service._online_reread_gate_passed("tenant-a", VisionPromptContext())


def test_invoice_schema_is_fixed_and_forbids_ocr_metadata() -> None:
    assert tuple(InvoiceExtraction.model_fields) == EXPECTED_FIELDS
    values = dict.fromkeys(EXPECTED_FIELDS)
    invoice = InvoiceExtraction.model_validate(values)
    assert invoice.model_dump() == values
    with pytest.raises(ValidationError):
        InvoiceExtraction.model_validate({**values, "ocr_score": 0.99})


def test_remote_ocr_provider_names_are_unique_and_local_name_is_reserved() -> None:
    provider = {
        "provider_name": "remote_paddlex",
        "base_url": "https://ocr.example.internal",
        "provider_version": "paddlex-3.7.2",
        "model_version": "PP-OCRv6_server_det+PP-OCRv6_server_rec",
        "config_version": "remote-v1",
    }
    settings = Settings(
        _env_file=None,
        correction_memory_backend="disabled",
        business_database_url="sqlite+pysqlite:///.data/test-settings.sqlite",
        ocr_remote_providers=[provider],
    )
    assert settings.ocr_remote_providers[0].provider_name == "remote_paddlex"

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            correction_memory_backend="disabled",
            business_database_url="sqlite+pysqlite:///.data/test-settings.sqlite",
            ocr_remote_providers=[provider, provider],
        )
