"""只读核对Cockpit保存配置与有界请求元数据，不读取凭据或请求正文。"""

import argparse
import json
import math
import sqlite3
import time
from hashlib import sha256
from pathlib import Path

from .report import safe_identifier

_CONFIG_FIELDS = (
    "enabled",
    "port",
    "gatewayMode",
    "routingStrategy",
    "maxRetryCredentials",
    "maxRetryIntervalMs",
    "disableCooling",
    "restrictFreeAccounts",
    "debugLogs",
    "requestPayloadLogging",
    "immediateSseResponse",
    "maxConcurrentImageRequests",
    "maxAccountConcurrency",
    "accountConcurrencyWaitMs",
    "activeTimeoutPresetId",
)
_TIMEOUT_FIELDS = (
    "legacyRequestReadTimeoutMs",
    "legacyUpstreamConnectTimeoutMs",
    "legacyStreamIdleTimeoutMs",
    "legacyStreamTotalTimeoutMs",
    "sidecarStreamOpenTimeoutMs",
    "sidecarStreamIdleTimeoutMs",
    "sidecarImageStreamOpenTimeoutMs",
    "sidecarImageStreamIdleTimeoutMs",
    "websocketConnectTimeoutMs",
    "websocketInitialMessageTimeoutMs",
    "websocketIdleTimeoutMs",
    "upstreamSendRetryAttempts",
    "upstreamSendRetryBaseDelayMs",
    "upstreamSendRetryMaxDelayMs",
    "singleAccountStatusRetryAttempts",
    "singleAccountStatusRetryBaseDelayMs",
    "singleAccountStatusRetryMaxDelayMs",
)


def _scalar(value: object) -> object:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if 0 <= value <= 10**15 and math.isfinite(value) else None
    return safe_identifier(value)


def _config(root: Path) -> dict[str, object]:
    try:
        path = root / "codex_local_access.json"
        if path.stat().st_size > 2_000_000:
            return {"status": "config_over_budget"}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"status": "config_invalid"}
        result = {key: _scalar(data.get(key)) for key in _CONFIG_FIELDS}
        accounts = data.get("accountIds")
        result["bound_account_count"] = len(accounts) if isinstance(accounts, list) else None
        timeouts = data.get("timeouts")
        result["timeouts"] = (
            {key: _scalar(timeouts.get(key)) for key in _TIMEOUT_FIELDS}
            if isinstance(timeouts, dict)
            else None
        )
        result.update(status="read", runtime_configuration_confirmed=False)
        return result
    except (OSError, ValueError):
        return {"status": "config_unavailable"}


def _attempts(raw: object) -> list[dict[str, object]] | None:
    if not isinstance(raw, str):
        return None
    try:
        values = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(values, list) or len(values) > 64:
        return None
    if any(not isinstance(value, dict) for value in values):
        return None
    return [
        {
            key: _scalar(item.get(key))
            for key in (
                "sequence",
                "transport",
                "status",
                "success",
                "failurePhase",
                "errorCategory",
            )
        }
        for item in values
    ]


def collect_cockpit_snapshot(
    root: Path,
    *,
    since_ms: int,
    until_ms: int,
    request_ids: tuple[str, ...] = (),
    limit: int = 100,
) -> dict[str, object]:
    if not 1 <= limit <= 200 or not 0 <= since_ms <= until_ms:
        raise ValueError("Invalid diagnostic bounds")
    if until_ms - since_ms > 86_400_000:
        raise ValueError("Diagnostic window exceeds one day")
    if len(request_ids) > 10 or any(not safe_identifier(value) for value in request_ids):
        raise ValueError("Invalid request references")
    packet: dict[str, object] = {
        "schema_version": "cockpit-diagnostic-v1",
        "saved_configuration": _config(root),
        "since_ms": since_ms,
        "until_ms": until_ms,
        "selection_mode": "request_ids" if request_ids else "time_window",
        "account_runtime_state": "not_observed",
        "requests": [],
        "limitations": [
            "saved_configuration_does_not_prove_runtime_configuration",
            "errors_do_not_prove_cooldown_quota_or_capability_filtering",
            "first_response_does_not_prove_valid_model_content",
            "client_sends_and_gateway_upstream_attempts_are_distinct",
        ],
    }
    path = root / "codex_local_access_logs.sqlite"
    connection = None
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        deadline = time.monotonic() + 3
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        where = "r.timestamp >= ? AND r.timestamp <= ?"
        parameters: tuple[object, ...] = (since_ms, until_ms)
        if request_ids:
            where = "r.request_id IN (" + ",".join("?" for _ in request_ids) + ")"
            parameters = request_ids
        rows = connection.execute(
            "SELECT r.request_id,r.timestamp,r.model_id,r.account_id,r.http_status,"
            "r.error_category,r.latency_ms,r.first_response_ms,d.failure_phase,"
            "CASE WHEN length(d.attempts_json)<=131072 THEN d.attempts_json END AS attempts "
            "FROM request_logs r LEFT JOIN request_diagnostics d ON d.request_id=r.request_id "
            f"WHERE {where} ORDER BY r.timestamp DESC LIMIT ?",
            (*parameters, limit + 1),
        ).fetchall()
        events = []
        for row in reversed(rows[:limit]):
            event = {
                key: _scalar(row[key])
                for key in (
                    "request_id",
                    "timestamp",
                    "model_id",
                    "http_status",
                    "error_category",
                    "latency_ms",
                    "first_response_ms",
                    "failure_phase",
                )
            }
            account = row["account_id"]
            event["account_reference"] = (
                sha256(account.encode()).hexdigest()[:16]
                if (isinstance(account, str) and account)
                else None
            )
            attempts = _attempts(row["attempts"])
            event["upstream_attempt_count"] = len(attempts) if attempts is not None else None
            event["upstream_attempts"] = attempts
            events.append(event)
        packet.update(status="read", requests=events, events_omitted=len(rows) > limit)
        if request_ids:
            observed = {event["request_id"] for event in events}
            packet["unmatched_request_ids"] = [
                value for value in request_ids if value not in observed
            ]
    except (OSError, sqlite3.Error):
        packet.update(status="logs_unavailable_or_schema_changed")
    finally:
        if connection is not None:
            connection.close()
    return packet


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / ".cockpit_tools")
    parser.add_argument("--since-ms", type=int)
    parser.add_argument("--until-ms", type=int)
    parser.add_argument("--request-id", action="append", default=[])
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    end = args.until_ms if args.until_ms is not None else int(time.time() * 1000)
    start = args.since_ms if args.since_ms is not None else max(0, end - 900_000)
    try:
        packet = collect_cockpit_snapshot(
            args.root,
            since_ms=start,
            until_ms=end,
            request_ids=tuple(args.request_id),
            limit=args.limit,
        )
    except ValueError:
        parser.error("Use a valid one-day window, 1..200 records and at most ten request IDs")
    print(json.dumps(packet, ensure_ascii=False))
    return 0 if packet["status"] == "read" else 2


if __name__ == "__main__":
    raise SystemExit(main())
