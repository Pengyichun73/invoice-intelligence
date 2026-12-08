import json

import pytest

from invoice_intelligence.diagnostics.remote_failure import remote_failure_kind
from invoice_intelligence.diagnostics.report import _safe_event, build_packet


@pytest.mark.parametrize(
    "event,kind",
    [
        (
            {"error_type": "APIConnectionError", "cause_type": "RemoteProtocolError"},
            "connection_closed",
        ),
        ({"error_type": "APITimeoutError"}, "timeout"),
        ({"cause_type": "gaierror"}, "dns_failure"),
        ({"cause_type": "SSLCertVerificationError"}, "tls_failure"),
        ({"outcome": "access_error"}, "access_denied"),
        ({"remote_status_code": 429}, "rate_limited"),
        ({"remote_status_code": 503}, "remote_server_error"),
        ({"remote_status_code": 503, "remote_error_code": "server_is_overloaded"},
         "upstream_overloaded"),
        ({"remote_status_code": 503, "remote_error_code": "no_available_account"},
         "gateway_no_available_account"),
        ({"remote_status_code": 502, "remote_error_code": "upstream_stream_error"},
         "upstream_stream_error"),
        ({"outcome": "circuit_open"}, "circuit_open"),
        ({"outcome": "success"}, None),
    ],
)
def test_failure_classification_uses_types_not_exception_body(event, kind):
    assert remote_failure_kind({**event, "message": "PRIVATE_VALUE"}) == kind


def test_legacy_disconnect_logs_gain_safe_guidance_without_extra_request():
    event = _safe_event(
        {
            "error_type": "APIConnectionError",
            "cause_type": "RemoteProtocolError",
            "attempt_number": 3,
            "latency_ms": 52000.5,
            "exception": "PRIVATE_VALUE",
        }
    )
    packet = build_packet(
        trace_id="trace", tenant_id="tenant", events=[event], matched=1, events_omitted=False
    )
    guidance = packet["remote_recovery"][0]
    assert guidance["failure_kind"] == "connection_closed"
    assert guidance["automatic_resubmission"] is False
    assert guidance["reset_existing_run_budget"] is False
    assert "PRIVATE_VALUE" not in json.dumps(packet)
    assert packet["events"][0]["attempt_number"] == 3


def test_circuit_open_is_marked_unsent_and_output_budget_is_preserved():
    event = _safe_event(
        {
            "outcome": "circuit_open",
            "error_type": "QwenRemoteUnavailableError",
            "request_sent": False,
        }
    )
    assert event["request_sent"] is False
    packet = build_packet(
        trace_id="trace",
        tenant_id="tenant",
        events=[event],
        matched=1,
        events_omitted=False,
        max_chars=1000,
    )
    assert len(json.dumps(packet, ensure_ascii=False)) <= 1000


def test_remote_code_and_request_reference_survive_packet_boundary():
    event = _safe_event({
        "remote_status_code": 503, "remote_error_code": "no_available_account",
        "remote_request_id": "synthetic-reference", "error_type": "InternalServerError",
        "error_message": "PRIVATE_ERROR_BODY",
    })
    packet = build_packet(
        trace_id="trace", tenant_id="tenant", events=[event], matched=1, events_omitted=False,
    )
    assert packet["events"][0]["remote_request_id"] == "synthetic-reference"
    assert packet["remote_recovery"][0]["failure_kind"] == "gateway_no_available_account"
    assert packet["remote_recovery"][0]["automatic_resubmission"] is False
    assert "PRIVATE" not in json.dumps(packet)
