"""业务拒绝日志仅保存固定原因码，不保存输入正文。"""
import logging

import pytest
from starlette.requests import Request

from invoice_intelligence.api.errors import _bad_request
from invoice_intelligence.application.errors import BadRequestError


@pytest.mark.asyncio
async def test_source_revision_rejection_logs_safe_code_and_trace(caplog):
    request = Request({"type": "http", "method": "POST", "path": "/source-revision",
                       "headers": [], "state": {"server_trace_id": "trace-synthetic"}})
    with caplog.at_level(logging.WARNING):
        response = await _bad_request(request, BadRequestError(
            "Selected OCR value box is not part of the saved evidence",
        ))
    assert response.status_code == 400
    record = caplog.records[-1]
    assert record.error_code == "source_revision.value_reference_missing"
    assert record.trace_id == "trace-synthetic"
    assert record.status_code == 400
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await _bad_request(request, BadRequestError("synthetic-sensitive-input"))
    assert caplog.records[-1].error_code == "bad_request"
    assert "synthetic-sensitive-input" not in caplog.text
