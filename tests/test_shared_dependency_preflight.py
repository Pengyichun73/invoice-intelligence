"""共享贯通入口必须先识别真实拓扑，不能按旧容器名称猜数据库归属。"""

import json
import sys
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

entry = import_module("branch_acceptance.shared_controller")


@pytest.mark.parametrize(("database", "error"), [
    ({}, "OriginalQueueUnknown"),
    ({"extraction_work_items": {"counts": {"extract:pending": 1}}}, "OriginalQueueNotDrained"),
    ({"extraction_work_items": {"counts": {"extract:unknown": 1}}}, "OriginalQueueNotDrained"),
    ({"extraction_work_items": {"counts": {}}}, None),
    ({"extraction_work_items": {"counts": {"extract:done": 2, "extract:failed": 1}}}, None),
])
def test_original_queue_must_have_explicit_drained_counts(monkeypatch, tmp_path, database, error):
    controller = import_module("branch_acceptance.controller")
    stop = tmp_path / "stop.json"
    stop.write_text('{"submission_stopped":true}', encoding="utf-8")
    monkeypatch.setattr(controller, "STOP", stop)
    monkeypatch.setattr(controller, "command", lambda *args, **kwargs: json.dumps({"baseline": database}))
    if error:
        with pytest.raises(RuntimeError, match=error):
            controller.baseline()
    else:
        assert controller.baseline()["database"] == database


def inventory(hybrid=False):
    names = ("api", "postgres", "postgres-checkpoint", "postgres-auth", "keycloak",
             "database-tunnel", "object-storage", "milvus", "etcd")
    rows = []
    for name in names:
        rows.append({
            "Name": f"/invoice-intelligence-{name}-1",
            "Config": {"Labels": {"com.docker.compose.project": "invoice-intelligence",
                                  "com.docker.compose.service": name}, "Env": []},
            "State": {"Status": "running", "Health": {"Status": "healthy"}},
            "HostConfig": {"RestartPolicy": {"Name": "no"}, "Memory": 1024},
        })
    business = "database-tunnel:5432" if hybrid else "postgres:5432"
    checkpoint = "database-tunnel:5433" if hybrid else "postgres-checkpoint:5432"
    auth = "database-tunnel:5434" if hybrid else "postgres-auth:5432"
    rows[0]["Config"]["Env"] = [
        f"INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL=postgresql+psycopg://user:fixture@{business}/business",
        f"INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN=postgresql://user:fixture@{checkpoint}/checkpoint",
    ]
    rows[4]["Config"]["Env"] = [f"KC_DB_URL=jdbc:postgresql://{auth}/auth"]
    return rows


def test_hybrid_fails_closed_without_exposing_credentials():
    report = entry.shared_dependency_preflight(inventory(hybrid=True))
    assert report["can_prepare"] is False
    assert report["topology"] == "hybrid"
    assert "hybrid_adapter_required" in report["blockers"]
    assert report["connectivity_verified"] is False
    text = json.dumps(report)
    assert "fixture" not in text and "user:" not in text


def test_legacy_local_topology_must_match_all_three_databases():
    report = entry.shared_dependency_preflight(inventory())
    assert report["can_prepare"] is True
    assert report["topology"] == "local"
    rows = inventory()
    rows[4]["Config"]["Env"] = ["KC_DB_URL=jdbc:postgresql://other-project:5432/auth"]
    assert entry.shared_dependency_preflight(rows)["can_prepare"] is False


@pytest.mark.parametrize("fault", ["missing", "stopped", "unhealthy", "owner", "restart",
                                  "wrong_port", "malformed", "duplicate"])
def test_unknown_unready_or_wrongly_owned_targets_are_rejected(fault):
    rows = inventory()
    if fault == "missing":
        rows.pop(1)
    elif fault == "stopped":
        rows[0]["State"]["Status"] = "exited"
    elif fault == "unhealthy":
        rows[1]["State"]["Health"]["Status"] = "unhealthy"
    elif fault == "owner":
        rows[1]["Config"]["Labels"]["com.docker.compose.project"] = "other-project"
    elif fault == "restart":
        rows[1]["HostConfig"]["RestartPolicy"]["Name"] = "always"
    elif fault == "wrong_port":
        rows[0]["Config"]["Env"][0] = rows[0]["Config"]["Env"][0].replace(":5432/", ":6432/")
    elif fault == "malformed":
        rows[0]["Config"]["Env"][0] = "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL=not-a-url"
    elif fault == "duplicate":
        rows.append(rows[0])
    report = entry.shared_dependency_preflight(rows)
    assert report["can_prepare"] is False and report["blockers"]


@pytest.mark.parametrize("arguments", [[], ["--preflight-only"], ["--folder", "not-opened"]])
def test_cli_preflight_blocks_before_lock_prepare_or_database_writes(monkeypatch, arguments):
    monkeypatch.setattr("sys.argv", ["run-shared-branches.py", *arguments])
    monkeypatch.setattr(entry, "command", Mock(side_effect=[
        "synthetic-container-id", json.dumps(inventory(hybrid=True))
    ]))
    prepare = Mock(side_effect=AssertionError("禁止进入有副作用的prepare"))
    monkeypatch.setattr(entry, "prepare", prepare)
    protection = import_module("branch_acceptance.protection")
    lock = Mock(side_effect=AssertionError("禁止取得执行锁"))
    monkeypatch.setattr(protection, "exclusive_run", lock)
    assert entry.main() == 2
    prepare.assert_not_called()
    lock.assert_not_called()


def test_inventory_failure_is_structured_and_does_not_copy_raw_error(monkeypatch):
    monkeypatch.setattr(entry, "command", Mock(side_effect=RuntimeError("private-diagnostic")))
    report = entry.inspect_shared_dependencies()
    assert report["can_prepare"] is False
    assert report["blockers"] == ["dependency_inventory_unavailable"]
    assert "private-diagnostic" not in json.dumps(report)


def test_prepared_baseline_drift_stops_before_compose(monkeypatch, tmp_path):
    for name, data in {
        "manifest.json": {"shared_database": True, "build_fingerprint": "same"},
        "compose.json": {}, "original-before.json": {"stop_digest": "before"},
    }.items():
        (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(entry, "validate_folder", lambda folder, root: folder)
    monkeypatch.setattr(entry, "validate_shared_config", Mock())
    monkeypatch.setattr(entry, "fingerprint", lambda: "same")
    monkeypatch.setattr(entry, "baseline", lambda: {"stop_digest": "after"})
    compose = Mock()
    monkeypatch.setattr(entry, "compose", compose)
    with pytest.raises(RuntimeError, match="PreparedBaselineChanged"):
        entry.execute(tmp_path)
    compose.assert_not_called()


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("query", ["host=database-tunnel", "hostaddr=127.0.0.1", "port=6432",
                                  "dbname=other", "service=other", "user=other",
                                  "application_name=unreviewed"])
def test_unreviewed_database_query_is_rejected_for_every_database(index, query):
    rows = inventory()
    target = rows[4]["Config"]["Env"] if index == 2 else rows[0]["Config"]["Env"]
    target[index if index < 2 else 0] += "?" + query
    report = entry.shared_dependency_preflight(rows)
    assert report["can_prepare"] is False
    assert "database_binding_invalid" in report["blockers"]
    assert "unreviewed" not in json.dumps(report)


def test_installed_sqlalchemy_query_replaces_authority_without_opening_connection():
    url = make_url("postgresql+psycopg://user@postgres:5432/business?host=database-tunnel")
    engine = create_engine(url)
    try:
        args, options = engine.dialect.create_connect_args(url)
        assert not args and url.host == "postgres" and options["host"] == "database-tunnel"
    finally:
        engine.dispose()
