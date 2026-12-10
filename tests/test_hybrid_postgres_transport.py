"""远端PG管理只验证命令及临时文件，不执行Docker／SQL。"""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.branch_acceptance.postgres_transport import HybridPostgresAdapter, TransportError

SUFFIX = "a1b2c3d4e5f6"
DATABASE = "branch_acceptance_" + SUFFIX
USER = "branch_test_" + SUFFIX


def adapter(tmp_path, enabled=True):
    private = tmp_path / ".data/c5/pgpass"
    private.parent.mkdir(parents=True)
    private.write_text("fixture-only", encoding="utf-8")
    work = tmp_path / "artifacts/branch-acceptance/case/backup"
    work.mkdir(parents=True)

    def run(operation):
        if operation.stdout_path:
            operation.stdout_path.write_bytes(b"PGDMP-fixture")

    runner = Mock(side_effect=run)
    transport = HybridPostgresAdapter(
        root=tmp_path,
        batch_suffix=SUFFIX,
        pgpass=private,
        artifact_folder=work.parent,
        runner=runner,
        execution_enabled=enabled,
    )
    return transport, runner, work


def test_default_execution_disabled_and_plan_contains_no_password(tmp_path):
    transport, runner, _ = adapter(tmp_path, enabled=False)
    plan = transport.plan_create("business", DATABASE, USER, "x" * 24)
    assert "database-tunnel" in plan.argv and "5432" in plan.argv
    assert "x" * 24 not in repr(plan) and "x" * 24 not in json.dumps(plan.public_summary())
    with pytest.raises(TransportError, match="execution_not_authorized"):
        transport.create_database("business", DATABASE, USER, "x" * 24)
    runner.assert_not_called()


@pytest.mark.parametrize("program", ["psql", "pg_dump", "pg_restore"])
def test_database_commands_never_wait_for_interactive_password(tmp_path, program):
    transport, _, _ = adapter(tmp_path)
    assert "--no-password" in transport._argv("business", DATABASE, program)


@pytest.mark.parametrize(
    "database",
    ["invoice_intelligence", "branch_acceptance_b1b2c3d4e5f6", DATABASE + ";drop", "postgres"],
)
def test_original_or_other_batch_database_is_rejected_before_runner(tmp_path, database):
    transport, runner, _ = adapter(tmp_path)
    with pytest.raises(TransportError):
        transport.create_database("business", database, USER)
    runner.assert_not_called()


def test_create_role_and_database_are_bounded_and_keep_partial_failure_unknown(tmp_path):
    transport, runner, _ = adapter(tmp_path)
    transport.create_database("business", DATABASE, USER, "x" * 24)
    operation = runner.call_args_list[0].args[0]
    assert "CREATE ROLE" in operation.stdin_text and "CREATE DATABASE" in operation.stdin_text
    assert "DROP" not in operation.stdin_text and "IF NOT EXISTS" not in operation.stdin_text
    assert "--network" in operation.argv and "invoice-intelligence_default" in operation.argv
    assert "--no-psqlrc" in operation.argv and operation.timeout_seconds <= 180
    assert "CREATE EXTENSION" in runner.call_args_list[1].args[0].stdin_text
    runner.side_effect = TimeoutError("private-error")
    with pytest.raises(TransportError, match="database_result_unknown"):
        transport.create_database("checkpoint", "branch_checkpoint_" + SUFFIX, USER, "x" * 24)
    assert runner.call_count == 3  # 不重试。


def test_restore_needs_fresh_target_and_archive_binding(tmp_path):
    transport, runner, work = adapter(tmp_path)
    archive = work / "business.dump"
    transport.dump("business", DATABASE, archive)
    with pytest.raises(TransportError, match="fresh_restore_target_required"):
        transport.restore("business", DATABASE + "_restore", archive)
    transport.create_database("business", DATABASE + "_restore", USER)
    original = archive.read_bytes()
    archive.write_bytes(b"tampered")
    with pytest.raises(TransportError, match="archive_binding_invalid"):
        transport.restore("business", DATABASE + "_restore", archive)
    archive.write_bytes(original)
    transport.restore("business", DATABASE + "_restore", archive)
    operation = runner.call_args.args[0]
    assert "pg_restore" in operation.argv and "--clean" not in operation.argv
    with pytest.raises(TransportError, match="fresh_restore_target_required"):
        transport.restore("business", DATABASE + "_restore", archive)


def test_wrong_kind_user_or_path_is_rejected(tmp_path):
    transport, runner, work = adapter(tmp_path)
    for kind, database, user in (
        ("auth", DATABASE, USER),
        ("checkpoint", DATABASE, USER),
        ("business", DATABASE, "invoice_intelligence"),
    ):
        with pytest.raises(TransportError):
            transport.plan_create(kind, database, user)
    with pytest.raises(TransportError):
        transport.dump("business", DATABASE, tmp_path / "outside.dump")
    runner.assert_not_called()


def test_archive_is_never_overwritten(tmp_path):
    transport, runner, work = adapter(tmp_path)
    archive = work / "business.dump"
    archive.write_bytes(b"keep")
    with pytest.raises(TransportError):
        transport.dump("business", DATABASE, archive)
    assert archive.read_bytes() == b"keep"
    runner.assert_not_called()


def test_existing_creator_routes_to_injected_adapter_without_local_fallback(tmp_path, monkeypatch):
    from scripts.branch_acceptance import shared_controller

    transport, runner, _ = adapter(tmp_path)
    legacy = Mock(side_effect=AssertionError("禁止旧本机docker exec"))
    monkeypatch.setattr(shared_controller, "command", legacy)
    shared_controller.create_database(
        "invoice-intelligence-postgres-1", DATABASE, USER, "x" * 24, adapter=transport
    )
    assert runner.call_count == 2
    legacy.assert_not_called()


def test_backup_rejects_wrong_batch_before_stopping_or_opening_config(tmp_path, monkeypatch):
    from scripts.branch_acceptance import shared_backup

    transport, runner, _ = adapter(tmp_path)
    stop = Mock(side_effect=AssertionError("禁止停服"))
    monkeypatch.setattr(shared_backup, "compose", stop)
    session = SimpleNamespace(
        folder=tmp_path,
        manifest={
            "shared_database": {
                "database": "invoice_intelligence",
                "checkpoint": "invoice_checkpoints",
                "user": USER,
            }
        },
    )
    with pytest.raises(TransportError, match="shared_batch_binding_mismatch"):
        shared_backup.backup_restore(session, database_adapter=transport)
    stop.assert_not_called()
    runner.assert_not_called()


def test_hybrid_restore_without_adapter_stops_before_any_side_effect(tmp_path):
    from scripts.branch_acceptance import shared_backup

    session = SimpleNamespace(
        folder=tmp_path,
        manifest={"database_transport": "hybrid", "shared_database": {}},
    )
    with pytest.raises(ValueError, match="Explicit database adapter required"):
        shared_backup.backup_restore(session)
    assert list(tmp_path.iterdir()) == []


def test_restore_timeout_cannot_be_replayed(tmp_path):
    transport, runner, work = adapter(tmp_path)
    archive = work / "business.dump"
    transport.dump("business", DATABASE, archive)
    transport.create_database("business", DATABASE + "_restore", USER)
    runner.side_effect = TimeoutError("private-response")
    with pytest.raises(TransportError, match="database_result_unknown"):
        transport.restore("business", DATABASE + "_restore", archive)
    count = runner.call_count
    with pytest.raises(TransportError, match="fresh_restore_target_required"):
        transport.restore("business", DATABASE + "_restore", archive)
    assert runner.call_count == count


def test_disabled_backup_cannot_stop_services_or_create_output(tmp_path, monkeypatch):
    from scripts.branch_acceptance import shared_backup

    transport, runner, work = adapter(tmp_path, enabled=False)
    stop = Mock(side_effect=AssertionError("禁止停服"))
    monkeypatch.setattr(shared_backup, "compose", stop)
    session = SimpleNamespace(
        folder=work.parent,
        manifest={
            "shared_database": {
                "database": DATABASE,
                "checkpoint": "branch_checkpoint_" + SUFFIX,
                "user": USER,
            }
        },
    )
    with pytest.raises(TransportError, match="execution_not_authorized"):
        shared_backup.backup_restore(session, database_adapter=transport)
    stop.assert_not_called()
    runner.assert_not_called()


def test_gateway_remote_ports_are_fixed_and_unknown_targets_are_rejected():
    from scripts.branch_acceptance.gateway import database_targets

    env = {
        "BRANCH_DB_TRANSPORT": "hybrid",
        "BRANCH_DB_HOST": "database-tunnel",
        "BRANCH_STORAGE_PREFIX": "branch-" + SUFFIX,
    }
    targets = database_targets(env)
    assert targets[:2] == [(15432, "database-tunnel", 5432), (15433, "database-tunnel", 5433)]
    for changed in (
        {"BRANCH_DB_TRANSPORT": "unknown"},
        {"BRANCH_DB_HOST": "other-project"},
        {"BRANCH_STORAGE_PREFIX": "original-business"},
    ):
        with pytest.raises(ValueError):
            database_targets({**env, **changed})


def test_real_runner_default_refuses_even_a_valid_plan(tmp_path, monkeypatch):
    from scripts.branch_acceptance import postgres_transport

    transport, _, _ = adapter(tmp_path)
    plan = transport.plan_create("business", DATABASE, USER)
    process = Mock(side_effect=AssertionError("禁止执行进程"))
    monkeypatch.setattr(postgres_transport.subprocess, "run", process)
    with pytest.raises(TransportError, match="execution_not_authorized"):
        postgres_transport.run_pg_operation(plan)
    process.assert_not_called()


def test_legacy_gateway_with_enabled_remote_adapter_never_stops_or_reads(tmp_path, monkeypatch):
    from scripts.branch_acceptance import shared_backup

    transport, runner, work = adapter(tmp_path)
    work.rmdir()  # 仅移除本用例刚创建的空临时目录。
    shared = {
        "database": DATABASE,
        "checkpoint": "branch_checkpoint_" + SUFFIX,
        "user": USER,
        "password": "fixture",
    }
    config = {
        "services": {
            "api": {
                "environment": {
                    "INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN": "postgresql://fixture@gateway/checkpoint"
                }
            },
            "gateway": {"environment": {"BRANCH_DB_HOST": "invoice-intelligence-postgres-1"}},
        }
    }
    (work.parent / "compose.json").write_text(json.dumps(config), encoding="utf-8")
    session = SimpleNamespace(
        folder=work.parent,
        manifest={"shared_database": shared, "ports": {"db": 15432, "checkpoint": 15433}},
    )
    stop = Mock(side_effect=AssertionError("禁止停服"))
    engine = Mock(side_effect=AssertionError("禁止SQL连接"))
    monkeypatch.setattr(shared_backup, "compose", stop)
    monkeypatch.setattr(shared_backup, "create_engine", engine)
    with pytest.raises(TransportError, match="hybrid_gateway_binding_invalid"):
        shared_backup.backup_restore(session, database_adapter=transport)
    stop.assert_not_called()
    engine.assert_not_called()
    runner.assert_not_called()


def runtime_binding():
    from scripts.branch_acceptance.environment import WORKERS

    project = "branch-acceptance-reuse-fixture"
    prefix = "branch-" + SUFFIX
    shared = {"database": DATABASE, "checkpoint": "branch_checkpoint_" + SUFFIX, "user": USER}
    env = {
        "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL": f"postgresql://{USER}@gateway:15432/{DATABASE}",
        "INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN": f"postgresql://{USER}@gateway:15433/{shared['checkpoint']}",
        "BRANCH_STORAGE_PREFIX": prefix,
        "INVOICE_INTELLIGENCE_QWEN_API_KEY": "".join(("synthetic", "-isolated-not-a-provider-key")),
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ENDPOINT_URL": "http://gateway:9000",
        "INVOICE_INTELLIGENCE_MILVUS_URI": "http://gateway:19530",
        "INVOICE_INTELLIGENCE_MILVUS_COLLECTION_PREFIX": "reuse_" + SUFFIX + "_examples",
        "INVOICE_INTELLIGENCE_MILVUS_ALIAS": "reuse_" + SUFFIX + "_examples_current",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_COLLECTION_PREFIX": "reuse_"
        + SUFFIX
        + "_fields",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_ALIAS": "reuse_" + SUFFIX + "_fields_current",
    }
    for key, suffix in (
        ("ORIGINALS", "originals"),
        ("RENDERED", "rendered"),
        ("DERIVED_TEXT", "text"),
    ):
        env[f"INVOICE_INTELLIGENCE_OBJECT_STORAGE_{key}_BUCKET"] = prefix + "-" + suffix
    env["INVOICE_INTELLIGENCE_MEMORY_GOLD_BUCKET"] = prefix + "-gold"
    for key in (
        "QWEN_COMPATIBLE_BASE_URL",
        "OCR_BASE_URL",
        "LOCAL_EMBEDDING_BASE_URL",
        "LOCAL_RERANK_BASE_URL",
    ):
        env["INVOICE_INTELLIGENCE_" + key] = "http://stub:8070"
    manifest = {
        "database_transport": "hybrid",
        "project": project,
        "image": "fixture",
        "storage_prefix": prefix,
        "shared_database": shared,
        "ports": {"api": 18200, "stub": 18070, "db": 25432, "checkpoint": 25433},
    }
    config = {
        "services": {
            name: {"image": "fixture", "networks": ["default"], "environment": dict(env)}
            for name in ("api", "migration", "stub", "gateway", *WORKERS)
        },
        "networks": {
            "default": {"internal": True},
            "shared": {"external": True, "name": "invoice-intelligence_default"},
        },
        "volumes": {},
    }
    config["services"]["gateway"].update(
        networks=["default", "shared"],
        environment={
            "BRANCH_API_HOST": project + "-api-1",
            "BRANCH_DB_HOST": "database-tunnel",
            "BRANCH_DB_TRANSPORT": "hybrid",
            "BRANCH_AUTH_HOST": "invoice-intelligence-keycloak-1",
            "BRANCH_STORAGE_PREFIX": prefix,
        },
        ports=[
            "127.0.0.1:18200:8000",
            "127.0.0.1:18070:8070",
            "127.0.0.1:25432:15432",
            "127.0.0.1:25433:15433",
        ],
    )
    return manifest, config


@pytest.mark.parametrize("fault", [None, "query", "port", "host_port", "legacy", "provider"])
def test_runtime_snapshot_gateway_and_admin_target_must_be_identical(tmp_path, fault):
    transport, runner, _ = adapter(tmp_path)
    manifest, config = runtime_binding()
    if fault == "query":
        for name, service in config["services"].items():
            if name != "gateway":
                service["environment"]["INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL"] += (
                    "?host=other"
                )
    elif fault == "port":
        for name, service in config["services"].items():
            if name != "gateway":
                service["environment"]["INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL"] = (
                    f"postgresql://{USER}@gateway:15433/{DATABASE}"
                )
    elif fault == "host_port":
        manifest["ports"]["db"] = 25434
    elif fault == "legacy":
        manifest.pop("database_transport")
    elif fault == "provider":
        config["services"]["api"]["environment"]["INVOICE_INTELLIGENCE_OCR_BASE_URL"] = (
            "https://other"
        )
    if fault:
        with pytest.raises(TransportError, match="hybrid_runtime_binding_invalid"):
            transport.validate_restore_environment(manifest, config)
    else:
        transport.validate_restore_environment(manifest, config)
    runner.assert_not_called()
