"""现有栈验收不能将环境漂移或只读成功误报为全局通过。"""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def module():
    spec = importlib.util.spec_from_file_location(
        "existing_acceptance", ROOT / "scripts/run-existing-acceptance.py"
    )
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


@pytest.mark.parametrize(
    "key,value",
    [
        ("browser_passed", False),
        ("business_unchanged", False),
        ("runtime_unchanged", False),
        ("source_changed", True),
        ("error_type", "TimeoutExpired"),
    ],
)
def test_each_required_protection_blocks_success(key, value):
    report = {
        "browser_passed": True,
        "business_unchanged": True,
        "runtime_unchanged": True,
        "source_changed": False,
    }
    assert module().accepted(report)
    report[key] = value
    assert not module().accepted(report)


def test_changed_image_or_container_blocks_runtime_gate():
    gate = module().inventory_matches
    before = [{"id": "original", "image": "sha256:first"}]
    assert gate(before, before)
    assert not gate(before, [{"id": "replacement", "image": "sha256:first"}])
    assert not gate(before, [{"id": "original", "image": "sha256:changed"}])


def test_failed_preflight_never_starts_browser(monkeypatch, tmp_path):
    entry = module()
    monkeypatch.setattr(entry, "fingerprint", lambda: "stable")

    def fail_preflight():
        raise RuntimeError("queue not drained")

    def forbidden(*args, **kwargs):
        pytest.fail("保护基线失败后不得执行浏览器")

    monkeypatch.setattr(entry, "baseline", fail_preflight)
    monkeypatch.setattr(entry.subprocess, "run", forbidden)
    report = entry.execute(tmp_path / "evidence")
    assert report["passed"] is False
    assert report["global_acceptance_passed"] is False
    assert report["error_type"] == "RuntimeError"


@pytest.mark.parametrize("status", [401, 403, 404, 409, 422, 500, 503])
def test_admin_http_failures_never_count_as_available(status):
    from branch_acceptance.live_policy import response_kind

    assert response_kind("admin", status) == "http_error"


def test_only_restricted_role_403_is_an_expected_denial():
    from branch_acceptance.live_policy import response_kind

    assert response_kind("reviewer", 403) == "expected_access_denial"
    assert response_kind("governor", 403) == "expected_access_denial"
    assert response_kind("reviewer", 404) == "http_error"
    assert response_kind("admin", 200) == "success"


def test_cancelled_queries_are_distinguished_from_connection_failures():
    from branch_acceptance.live_policy import request_failure_kind

    assert request_failure_kind("GET", "net::ERR_ABORTED") == "cancelled_read"
    assert request_failure_kind("POST", "net::ERR_ABORTED") == "request_error"
    assert request_failure_kind("GET", "net::ERR_CONNECTION_REFUSED") == "request_error"
