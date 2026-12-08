"""共享验收必须拒绝原业务库、外网模型和重建中间件。"""

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


@pytest.mark.parametrize(
    "name", ["invoice_intelligence", "branch_acceptance", "postgres", "x;drop database x"]
)
def test_original_or_unscoped_database_is_rejected(name):
    from branch_acceptance.shared_controller import validate_database

    with pytest.raises(ValueError):
        validate_database(name)


def test_only_owned_fresh_database_and_restore_namespace_are_accepted():
    from branch_acceptance.shared_controller import validate_database

    assert validate_database("branch_acceptance_a1b2c3d4e5f6")
    assert validate_database("branch_checkpoint_a1b2c3d4e5f6_restore")


def test_protection_rejects_original_role_before_sql_execution(monkeypatch):
    from branch_acceptance import shared_controller as entry

    monkeypatch.setattr(entry, "command", lambda *a, **k: pytest.fail("must not execute SQL"))
    with pytest.raises(ValueError):
        entry.create_database(
            "invoice-intelligence-postgres-1",
            "branch_acceptance_a1b2c3d4e5f6",
            "invoice_intelligence",
        )


@pytest.mark.parametrize(
    "fault",
    [
        "middleware",
        "network",
        "provider",
        "database",
        "migration",
        "checkpoint",
        "alias",
        "gateway",
    ],
)
def test_unsafe_shared_environment_is_rejected(fault):
    from branch_acceptance.environment import WORKERS
    from branch_acceptance.shared_controller import validate_shared_config

    env = {
        "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL": "postgresql://branch_test_a1b2c3d4e5f6:synthetic@gateway/branch_acceptance_a1b2c3d4e5f6",
        "BRANCH_STORAGE_PREFIX": "branch-a1b2c3d4e5f6",
        "INVOICE_INTELLIGENCE_QWEN_API_KEY": "synthetic-isolated-not-a-provider-key",
        "INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN": "postgresql://branch_test_a1b2c3d4e5f6:synthetic@gateway:15433/branch_checkpoint_a1b2c3d4e5f6",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ENDPOINT_URL": "http://gateway:9000",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ORIGINALS_BUCKET": "branch-a1b2c3d4e5f6-originals",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_RENDERED_BUCKET": "branch-a1b2c3d4e5f6-rendered",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_DERIVED_TEXT_BUCKET": "branch-a1b2c3d4e5f6-text",
        "INVOICE_INTELLIGENCE_MEMORY_GOLD_BUCKET": "branch-a1b2c3d4e5f6-gold",
        "INVOICE_INTELLIGENCE_MILVUS_URI": "http://gateway:19530",
        "INVOICE_INTELLIGENCE_MILVUS_COLLECTION_PREFIX": "reuse_a1b2c3d4e5f6_examples",
        "INVOICE_INTELLIGENCE_MILVUS_ALIAS": "reuse_a1b2c3d4e5f6_examples_current",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_COLLECTION_PREFIX": "reuse_a1b2c3d4e5f6_fields",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_ALIAS": "reuse_a1b2c3d4e5f6_fields_current",
        **{
            k: "http://stub:8070"
            for k in (
                "INVOICE_INTELLIGENCE_QWEN_COMPATIBLE_BASE_URL",
                "INVOICE_INTELLIGENCE_OCR_BASE_URL",
                "INVOICE_INTELLIGENCE_LOCAL_EMBEDDING_BASE_URL",
                "INVOICE_INTELLIGENCE_LOCAL_RERANK_BASE_URL",
            )
        },
    }
    manifest = {
        "project": "branch-acceptance-reuse-synthetic",
        "image": "synthetic",
        "storage_prefix": "branch-a1b2c3d4e5f6",
        "shared_database": {
            "database": "branch_acceptance_a1b2c3d4e5f6",
            "checkpoint": "branch_checkpoint_a1b2c3d4e5f6",
            "user": "branch_test_a1b2c3d4e5f6",
        },
    }
    config = {
        "services": {
            name: {"image": "synthetic", "networks": ["default"], "environment": env}
            for name in ("api", "migration", "stub", "gateway", *WORKERS)
        },
        "networks": {
            "default": {"internal": True},
            "shared": {"external": True, "name": "invoice-intelligence_default"},
        },
        "volumes": {},
    }
    import json

    config = json.loads(json.dumps(config))
    config["services"]["gateway"].update(
        networks=["default", "shared"],
        environment={
            "BRANCH_API_HOST": manifest["project"] + "-api-1",
            "BRANCH_DB_HOST": "invoice-intelligence-postgres-1",
            "BRANCH_AUTH_HOST": "invoice-intelligence-keycloak-1",
            "BRANCH_STORAGE_PREFIX": manifest["storage_prefix"],
        },
    )
    validate_shared_config(config, manifest)
    broken = copy.deepcopy(config)
    if fault == "middleware":
        broken["services"]["postgres"] = {}
    elif fault == "network":
        broken["services"]["api"]["networks"] = ["default", "shared"]
    elif fault == "provider":
        broken["services"]["api"]["environment"]["INVOICE_INTELLIGENCE_OCR_BASE_URL"] = (
            "https://remote.invalid"
        )
    elif fault == "database":
        broken["services"]["api"]["environment"]["INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL"] = (
            "postgresql://u:p@gateway/invoice_intelligence"
        )
    elif fault == "migration":
        broken["services"]["migration"]["environment"][
            "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL"
        ] = "postgresql://u:p@gateway/invoice_intelligence"
    elif fault == "checkpoint":
        broken["services"]["api"]["environment"]["INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN"] = (
            "postgresql://u:p@gateway/invoice_checkpoints"
        )
    elif fault == "alias":
        broken["services"]["api"]["environment"]["INVOICE_INTELLIGENCE_MILVUS_ALIAS"] = (
            "original_active"
        )
    else:
        broken["services"]["gateway"]["environment"]["BRANCH_STORAGE_PREFIX"] = "invoice"
    with pytest.raises(ValueError):
        validate_shared_config(broken, manifest)


def test_business_bucket_restore_is_rejected_before_any_storage_call():
    from branch_acceptance.shared_objects import guarded_buckets

    env = {
        "BRANCH_STORAGE_PREFIX": "branch-a1b2c3d4e5f6",
        "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL": "postgresql://synthetic/branch_acceptance_a1b2c3d4e5f6",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ORIGINALS_BUCKET": "invoice-originals",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_RENDERED_BUCKET": "invoice-rendered",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_DERIVED_TEXT_BUCKET": "invoice-derived-text",
        "INVOICE_INTELLIGENCE_MEMORY_GOLD_BUCKET": "branch-gold",
    }
    with pytest.raises(ValueError):
        guarded_buckets(env)


def test_missing_or_failed_required_branch_cannot_be_reported_as_complete():
    from branch_acceptance.shared_controller import REQUIRED_CASES, complete_cases

    rows = [{"id": name, "status": "passed"} for name in REQUIRED_CASES]
    assert complete_cases({"passed": True, "scenarios": rows})
    assert not complete_cases({"passed": True, "scenarios": rows[:-1]})
    rows[0]["status"] = "failed"
    assert not complete_cases({"passed": True, "scenarios": rows})


def test_runtime_digest_ignores_registration_but_detects_release_and_tenant_changes():
    import hashlib
    import json

    from branch_acceptance.baseline import RELEASE_DIGEST_CODE

    namespace = {"hashlib": hashlib, "json": json}
    exec(RELEASE_DIGEST_CODE, namespace)
    digest = namespace["release_digest"]
    current = {
        "operation": "tenant-a-runtime",
        "idempotency_key": "current",
        "response_json": {
            "protocol": "catalog-runtime-v1",
            "release_reference": {"object_id": "test", "checksum": "a" * 64},
            "paused": False,
        },
    }
    heartbeat = {
        "operation": "service",
        "idempotency_key": "new-instance",
        "response_json": {
            "protocol": "catalog-runtime-v1",
            "role": "api",
        },
    }
    assert digest([current]) == digest([current, heartbeat])
    changed = copy.deepcopy(current)
    changed["response_json"]["paused"] = True
    assert digest([current]) != digest([changed])
    changed = copy.deepcopy(current)
    changed["response_json"]["release_reference"]["checksum"] = "b" * 64
    assert digest([current]) != digest([changed])
    changed = {**current, "operation": "tenant-b-runtime"}
    assert digest([current]) != digest([changed])


def test_auth_helper_closes_an_already_open_http_session(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from branch_acceptance import shared_controller as entry

    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets/keycloak_admin_password.txt").write_text("synthetic", encoding="utf-8")

    class Client:
        headers = {}
        closed = False

        def post(self, *args, **kwargs):
            return SimpleNamespace(status_code=200, json=lambda: {"access_token": "synthetic"})

        def close(self):
            self.closed = True

    client = Client()
    monkeypatch.setattr(entry, "ROOT", tmp_path)
    monkeypatch.setattr(entry.httpx, "Client", lambda **kwargs: client)
    with entry.auth_admin() as opened:
        assert opened is client and not client.closed
    assert client.closed


def test_head_proxy_preserves_original_object_size_without_a_body():
    from branch_acceptance.gateway import response_length

    assert response_length("HEAD", "1536", b"") == "1536"
    assert response_length("GET", "999", b"synthetic") == "9"


def test_real_proxy_head_reports_the_upstream_object_size():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx
    from branch_acceptance.gateway import handler

    class ObjectServer(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", "1536")
            self.end_headers()

        def log_message(self, *args):
            pass

    backend = ThreadingHTTPServer(("127.0.0.1", 0), ObjectServer)
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), handler("127.0.0.1", backend.server_port))
    threads = [
        threading.Thread(target=server.serve_forever, daemon=True) for server in (backend, proxy)
    ]
    for thread in threads:
        thread.start()
    try:
        response = httpx.head(f"http://127.0.0.1:{proxy.server_port}/synthetic", trust_env=False)
        assert response.status_code == 200
        assert response.headers["Content-Length"] == "1536"
        assert response.content == b""
    finally:
        for server in (proxy, backend):
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=2)


def test_idle_tcp_proxy_keeps_the_checkpointer_session_alive(monkeypatch):
    from branch_acceptance import gateway

    class Peer:
        def __init__(self):
            self.received = []
            self.chunks = iter((b"synthetic query after idle", b""))

        def recv(self, size):
            return next(self.chunks)

        def sendall(self, value):
            self.received.append(value)

    source, target = Peer(), Peer()
    events = iter(([], [source], [source]))
    monkeypatch.setattr(gateway.select, "select", lambda *args: (next(events), [], []))
    gateway.relay_stream(source, target)
    assert target.received == [b"synthetic query after idle"]
