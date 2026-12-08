import json
import sqlite3

import pytest

from invoice_intelligence.diagnostics.cockpit import collect_cockpit_snapshot


def fixture(tmp_path):
    (tmp_path / "codex_local_access.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "port": 11341,
                "apiKey": "PRIVATE_CREDENTIAL",
                "accountIds": ["PRIVATE_ACCOUNT"],
                "activeTimeoutPresetId": "long_wait",
                "timeouts": {"sidecarImageStreamIdleTimeoutMs": 180000, "token": "PRIVATE_TOKEN"},
            }
        ),
        encoding="utf-8",
    )
    path = tmp_path / "codex_local_access_logs.sqlite"
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE request_logs (request_id TEXT,timestamp INTEGER,model_id TEXT,"
            "account_id TEXT,http_status INTEGER,error_category TEXT,latency_ms REAL,"
            "first_response_ms REAL,error_message TEXT)"
        )
        c.execute(
            "CREATE TABLE request_diagnostics (request_id TEXT,failure_phase TEXT,"
            "attempts_json TEXT,payloads_json TEXT)"
        )
        for request, stamp, code, phase, attempts in (
            (
                "r1",
                100,
                "upstream_error",
                "upstream",
                [
                    {
                        "sequence": 1,
                        "status": 503,
                        "failurePhase": "upstream",
                        "accountId": "PRIVATE_ACCOUNT",
                        "payload": "PRIVATE_VALUE",
                    }
                ],
            ),
            ("r2", 200, "no_available_account", "routing", []),
        ):
            c.execute(
                "INSERT INTO request_logs VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    request,
                    stamp,
                    "synthetic-model",
                    "PRIVATE_ACCOUNT",
                    503,
                    code,
                    20,
                    5,
                    "PRIVATE_ERROR_BODY",
                ),
            )
            c.execute(
                "INSERT INTO request_diagnostics VALUES (?,?,?,?)",
                (
                    request,
                    phase,
                    json.dumps(attempts),
                    "PRIVATE_PROMPT",
                ),
            )
    return path


def test_readonly_snapshot_preserves_references_and_separates_attempts(tmp_path):
    path = fixture(tmp_path)
    before = path.read_bytes()
    packet = collect_cockpit_snapshot(tmp_path, since_ms=0, until_ms=500)
    assert packet["status"] == "read"
    assert packet["saved_configuration"]["bound_account_count"] == 1
    assert packet["saved_configuration"]["runtime_configuration_confirmed"] is False
    assert packet["account_runtime_state"] == "not_observed"
    assert [row["request_id"] for row in packet["requests"]] == ["r1", "r2"]
    assert [row["upstream_attempt_count"] for row in packet["requests"]] == [1, 0]
    assert packet["requests"][0]["account_reference"] == packet["requests"][1]["account_reference"]
    assert "PRIVATE" not in json.dumps(packet)
    assert path.read_bytes() == before


def test_limit_and_explicit_reference_queries_are_bounded(tmp_path):
    fixture(tmp_path)
    packet = collect_cockpit_snapshot(tmp_path, since_ms=0, until_ms=500, limit=1)
    assert packet["events_omitted"] is True
    assert packet["requests"][0]["request_id"] == "r2"
    packet = collect_cockpit_snapshot(
        tmp_path,
        since_ms=300,
        until_ms=500,
        request_ids=("r1", "missing"),
    )
    assert packet["requests"][0]["request_id"] == "r1"
    assert packet["unmatched_request_ids"] == ["missing"]


def test_missing_artifacts_do_not_create_database_or_claim_success(tmp_path):
    packet = collect_cockpit_snapshot(tmp_path, since_ms=0, until_ms=500)
    assert packet["status"] == "logs_unavailable_or_schema_changed"
    assert packet["saved_configuration"]["status"] == "config_unavailable"
    assert list(tmp_path.iterdir()) == []


def test_schema_drift_and_unknown_attempts_are_explicit(tmp_path):
    fixture(tmp_path)
    with sqlite3.connect(tmp_path / "codex_local_access_logs.sqlite") as c:
        c.execute("UPDATE request_diagnostics SET attempts_json='invalid' WHERE request_id='r1'")
    packet = collect_cockpit_snapshot(tmp_path, since_ms=0, until_ms=500)
    assert packet["requests"][0]["upstream_attempt_count"] is None
    with sqlite3.connect(tmp_path / "codex_local_access_logs.sqlite") as c:
        c.execute("DROP TABLE request_diagnostics")
    assert collect_cockpit_snapshot(tmp_path, since_ms=0, until_ms=500)["status"] != "read"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"since_ms": 500, "until_ms": 0},
        {"since_ms": 0, "until_ms": 86400001},
        {"since_ms": 0, "until_ms": 500, "limit": 201},
        {"since_ms": 0, "until_ms": 500, "request_ids": ("invalid reference",)},
    ],
)
def test_invalid_bounds_are_rejected(tmp_path, kwargs):
    with pytest.raises(ValueError):
        collect_cockpit_snapshot(tmp_path, **kwargs)
