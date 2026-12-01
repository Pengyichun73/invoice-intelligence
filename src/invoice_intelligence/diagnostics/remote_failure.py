"""按固定异常类别及受限错误码提供诊断，不读取异常正文或推断远端根因。"""

from typing import Any


def remote_failure_kind(event: dict[str, Any]) -> str | None:
    outcome = event.get("outcome")
    names = {event.get("error_type"), event.get("cause_type")}
    if outcome == "circuit_open":
        return "circuit_open"
    fixed = event.get("failure_kind")
    if fixed in {
        "connection_closed",
        "timeout",
        "dns_failure",
        "tls_failure",
        "access_denied",
        "rate_limited",
        "remote_server_error",
        "connection_failure",
        "upstream_overloaded",
        "gateway_no_available_account",
        "upstream_stream_error",
        "queue_full",
        "queue_timeout",
    }:
        return str(fixed)
    if "LocalRequestQueueFull" in names:
        return "queue_full"
    if "LocalRequestQueueTimeout" in names:
        return "queue_timeout"
    code = event.get("remote_error_code")
    if code == "no_available_account":
        return "gateway_no_available_account"
    if code == "upstream_stream_error":
        return "upstream_stream_error"
    if code == "server_is_overloaded":
        return "upstream_overloaded"
    if "RemoteProtocolError" in names:
        return "connection_closed"
    if names & {"APITimeoutError", "ReadTimeout", "ConnectTimeout", "PoolTimeout"}:
        return "timeout"
    if names & {"gaierror"}:
        return "dns_failure"
    if names & {"SSLError", "SSLCertVerificationError"}:
        return "tls_failure"
    if outcome == "access_error" or names & {"AuthenticationError", "PermissionDeniedError"}:
        return "access_denied"
    if names & {"RateLimitError"} or event.get("remote_status_code") == 429:
        return "rate_limited"
    status = event.get("remote_status_code")
    if type(status) is int and status >= 500:
        return "remote_server_error"
    if names & {"APIConnectionError", "ConnectError", "ConnectionRefusedError"}:
        return "connection_failure"
    return None


def remote_recovery_guidance(kind: str) -> dict[str, Any]:
    action = {
        "connection_closed": "inspect_inference_and_gateway_disconnects",
        "timeout": "inspect_inference_latency_and_timeout_layers",
        "dns_failure": "inspect_container_dns",
        "tls_failure": "inspect_tls_certificate_and_network_path",
        "access_denied": "inspect_credential_and_permissions",
        "rate_limited": "inspect_provider_quota_and_rate_limit",
        "remote_server_error": "inspect_provider_service_health",
        "connection_failure": "inspect_endpoint_and_container_network",
        "circuit_open": "inspect_prior_failures_and_wait_for_circuit_recovery",
        "upstream_overloaded": "inspect_upstream_capacity_and_retry_after",
        "gateway_no_available_account": "inspect_model_routes_account_pool_and_cooldown",
        "upstream_stream_error": "inspect_upstream_stream_end_and_gateway_read_failure",
        "queue_full": "wait_for_local_capacity_without_resetting_send_budget",
        "queue_timeout": "inspect_local_queue_wait_and_gateway_capacity",
    }.get(kind, "inspect_scoped_logs")
    return {
        "failure_kind": kind,
        "next_action": action,
        "automatic_resubmission": False,
        "reset_existing_run_budget": False,
        "endpoint_reachable_does_not_confirm_inference_recovered": True,
    }
