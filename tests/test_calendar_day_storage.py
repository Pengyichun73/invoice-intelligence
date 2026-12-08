"""日期类型、受控JSON持久化及历史API读取契约。"""

from copy import deepcopy
from datetime import date, datetime

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from invoice_intelligence.api.schemas.workflows import ExtractionResultResponse
from invoice_intelligence.application.errors import BadRequestError
from invoice_intelligence.application.services.memory_gold import MemoryGoldService
from invoice_intelligence.config.settings import Settings
from invoice_intelligence.domain.extraction import ExtractionResult
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.persistence.sqlalchemy_models import ExtractionResultRow
from invoice_intelligence.infrastructure.serialization.pydantic import PydanticExtractionStateCodec


def result(value):
    values = dict.fromkeys(InvoiceExtraction.model_fields)
    values.update(bookkeeping_datetime=value, invoice_date="2028年2月29日 15:40:25")
    return ExtractionResult(InvoiceExtraction.model_validate(values), (), ())


@pytest.mark.parametrize("value", [
    "2028-02-29", "2028/02/29", "2028年2月29日", "2028-02-29T23:30:00-08:00",
    datetime(2028, 2, 29, 15, 40), date(2028, 2, 29),
])
def test_new_entity_and_json_store_date_without_clock(value):
    extraction = result(value)
    codec = PydanticExtractionStateCodec()
    payload = codec.dump(extraction)
    assert type(extraction.invoice.bookkeeping_datetime) is date
    assert payload["invoice"]["bookkeeping_datetime"] == "2028-02-29"
    assert payload["invoice"]["invoice_date"] == "2028-02-29"
    engine = create_engine("sqlite:///:memory:")
    try:
        ExtractionResultRow.__table__.create(engine)
        with Session(engine) as session:
            session.add(ExtractionResultRow(
                run_id="synthetic-run", document_id="synthetic-document", result_json=payload,
                created_at=datetime(2028, 2, 29),
            ))
            session.commit()
            stored = session.get(ExtractionResultRow, "synthetic-run")
            assert stored.result_json["invoice"]["bookkeeping_datetime"] == "2028-02-29"
            decoded = codec.load(stored.result_json, InvoiceExtraction)
            assert decoded.invoice.bookkeeping_datetime == date(2028, 2, 29)
            response = ExtractionResultResponse.model_validate(stored.result_json)
            assert response.model_dump(mode="json")["invoice"]["bookkeeping_datetime"] == (
                "2028-02-29"
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("value", ["2026-02-29", "2028-13-01", "2028-02-29 unknown", 0, True])
def test_new_entity_rejects_invalid_dates_and_numeric_timestamps(value):
    with pytest.raises(ValidationError):
        result(value)


@pytest.mark.parametrize("legacy_v3", [False, True])
def test_historical_api_preserves_timestamp_and_original_payload(legacy_v3):
    payload = PydanticExtractionStateCodec().dump(result("2028-02-29"))
    payload["invoice"]["bookkeeping_datetime"] = "2028-02-29T15:40:25+08:00"
    if legacy_v3:
        payload["invoice"]["attribute_2"] = "historical"
    original = deepcopy(payload)
    response = ExtractionResultResponse.model_validate(payload)
    assert response.model_dump(mode="json")["invoice"]["bookkeeping_datetime"] == (
        "2028-02-29T15:40:25+08:00"
    )
    assert payload == original


def test_calendar_day_schema_and_catalog_have_new_versions():
    defaults = Settings.model_construct()
    assert defaults.invoice_schema_version == "5.0.0"
    assert defaults.field_semantic_base_catalog_version == "field-semantics-base-v5"
    schema = InvoiceExtraction.model_json_schema()
    for field in ("invoice_date", "bookkeeping_datetime"):
        assert schema["properties"][field]["anyOf"][0]["format"] == "date"


@pytest.mark.parametrize("version", ["4.0.0", "5.0.0", "unknown"])
def test_gold_version_compatibility_does_not_silently_rebind(version):
    versions = {
        "schema_version": version, "model_version": "synthetic-model",
        "prompt_version": "synthetic-prompt", "catalog_version": "synthetic-catalog",
        "index_version": "",
    }
    original = dict(versions)
    if version == "unknown":
        with pytest.raises(BadRequestError):
            MemoryGoldService._validate_bindings("synthetic-template", versions)
    else:
        MemoryGoldService._validate_bindings("synthetic-template", versions)
    assert versions == original
