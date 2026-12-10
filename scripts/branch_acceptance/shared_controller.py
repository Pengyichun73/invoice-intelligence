"""复用开发中间件，仅创建独立测试库／Bucket／Collection和有限测试进程。"""

import argparse
import json
import re
import secrets
import shutil
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from .controller import (
    OUTPUT,
    ROOT,
    baseline,
    baseline_matches,
    command,
    compose,
    fingerprint,
    original_inventory,
    port,
    wait_http,
)
from .environment import (
    WORKERS,
    compose_config,
    create_accounts,
    create_secrets,
    realm_config,
    validate_folder,
    write_json,
)

REQUIRED_CASES = frozenset(
    {
        "AUTH-01",
        "DOC-01",
        "EXT-01",
        "FLD-01",
        "REV-01",
        "MEM-01",
        "GOLD-01",
        "FIN-01",
        "TRX-01",
        "WRK-01",
        "PRV-01",
        "PRV-02",
        "NET-01",
        "OBJ-01",
        "BAT-01",
        "HAR-01",
        "HAR-02",
        "TRN-01",
        "PRO-01",
        "TRN-02",
        "PRO-02",
        "CC-01",
        "CC-02",
        "EVA-01",
        "REL-02",
        "LIFE-01",
        "UI-01",
        "BKP-01",
    }
)

DEPENDENCY_SERVICES = frozenset({
    "api", "postgres", "postgres-checkpoint", "postgres-auth", "database-tunnel",
    "keycloak", "object-storage", "milvus", "etcd",
})


def shared_dependency_preflight(inventory):
    """只读识别旧执行器的适用范围，不启动容器或查询业务库。"""
    blockers = []
    rows = {}
    for row in inventory:
        config = row.get("Config", {})
        labels = config.get("Labels") or {}
        service = labels.get("com.docker.compose.service")
        if service not in DEPENDENCY_SERVICES:
            continue
        if (labels.get("com.docker.compose.project") != "invoice-intelligence"
                or row.get("Name") != f"/invoice-intelligence-{service}-1"):
            blockers.append("dependency_owner_mismatch")
        if service in rows:
            blockers.append("ambiguous_dependency")
        rows[service] = row

    def environment(service):
        return dict(value.split("=", 1) for value in
                    rows.get(service, {}).get("Config", {}).get("Env", []) if "=" in value)

    api_env, auth_env = environment("api"), environment("keycloak")
    urls = {
        "business": api_env.get("INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL", ""),
        "checkpoint": api_env.get("INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN", ""),
        "auth": auth_env.get("KC_DB_URL", "").removeprefix("jdbc:"),
    }
    endpoints = {}
    for kind, value in urls.items():
        try:
            url = make_url(value)
            # libpq／SQLAlchemy可用query覆盖host、port、dbname或service。
            # 旧入口只支持已核对的无query绑定，未知选项必须重新审定。
            if (url.drivername not in {"postgresql", "postgresql+psycopg"}
                    or not url.database or url.query):
                raise ValueError("PostgreSQL binding required")
            endpoints[kind] = (url.host, url.port or 5432)
        except (ArgumentError, TypeError, ValueError):
            blockers.append("database_binding_invalid")
    local = {"business": ("postgres", 5432), "checkpoint": ("postgres-checkpoint", 5432),
             "auth": ("postgres-auth", 5432)}
    hybrid = {"business": ("database-tunnel", 5432), "checkpoint": ("database-tunnel", 5433),
              "auth": ("database-tunnel", 5434)}
    topology = "local" if endpoints == local else "hybrid" if endpoints == hybrid else "unknown"
    if topology != "local":
        blockers.append("hybrid_adapter_required" if topology == "hybrid"
                        else "database_topology_unrecognized")
    required = {"api", "keycloak", "object-storage", "milvus", "etcd"}
    required |= {"database-tunnel"} if topology == "hybrid" else {
        "postgres", "postgres-checkpoint", "postgres-auth"
    }
    for service in sorted(required):
        row = rows.get(service)
        if row is None:
            blockers.append("dependency_missing:" + service)
            continue
        state = row.get("State", {})
        if state.get("Status") != "running" or state.get("Health", {}).get("Status") not in {
            None, "healthy"
        }:
            blockers.append("dependency_not_ready:" + service)
        if row.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") != "no":
            blockers.append("automatic_restart_policy:" + service)
    return {
        "topology": topology,
        "can_prepare": not blockers,
        "connectivity_verified": False,
        "blockers": sorted(set(blockers)),
        "database_targets": {kind: {"host": host if host in {
            "postgres", "postgres-checkpoint", "postgres-auth", "database-tunnel"
        } else "unrecognized", "port": port} for kind, (host, port) in endpoints.items()},
        "services": {name: {
            "status": row.get("State", {}).get("Status"),
            "restart": row.get("HostConfig", {}).get("RestartPolicy", {}).get("Name"),
            "memory_limit_mib": row.get("HostConfig", {}).get("Memory", 0) // 1024 ** 2,
        } for name, row in sorted(rows.items())},
    }


def inspect_shared_dependencies():
    try:
        identities = command([
            "docker", "ps", "-a", "-q", "--filter",
            "label=com.docker.compose.project=invoice-intelligence",
        ]).splitlines()
        inventory = json.loads(command(["docker", "inspect", *identities])) if identities else []
        return shared_dependency_preflight(inventory)
    except (RuntimeError, ValueError, TypeError):
        return {"can_prepare": False, "connectivity_verified": False,
                "topology": "unknown", "blockers": ["dependency_inventory_unavailable"]}


def complete_cases(report):
    rows = report.get("scenarios", [])
    return (
        report.get("passed") is True
        and REQUIRED_CASES <= {row["id"] for row in rows if row["status"] == "passed"}
        and all(row["status"] == "passed" for row in rows)
    )


def validate_database(name):
    if not re.fullmatch(r"branch_(?:acceptance|checkpoint)_[a-f0-9]{12}(?:_restore)?", name):
        raise ValueError("Only uniquely named test databases are allowed")
    return name


def validate_shared_config(config, manifest):
    """拒绝创建依赖容器、共用业务库或给应用开放外网。"""
    shared = manifest["shared_database"]
    validate_database(shared["database"])
    validate_database(shared["checkpoint"])
    if not manifest["project"].startswith("branch-acceptance-reuse-"):
        raise ValueError("Dedicated reuse project required")
    allowed = {"api", "migration", "stub", "gateway", *WORKERS}
    if set(config["services"]) != allowed or config.get("volumes"):
        raise ValueError("Shared middleware must not be recreated or mounted")
    if config["networks"] != {
        "default": {"internal": True},
        "shared": {"external": True, "name": "invoice-intelligence_default"},
    }:
        raise ValueError("Fixed internal/shared networks required")
    env = config["services"]["api"]["environment"]
    from sqlalchemy.engine import make_url

    url = make_url(env["INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL"])
    if (
        url.database != shared["database"]
        or url.username != shared["user"]
        or url.host != "gateway"
    ):
        raise ValueError("Dedicated database binding required")
    for name, service in config["services"].items():
        if service["image"] != manifest["image"]:
            raise ValueError("One verified application image required")
        if name != "gateway" and service.get("networks") != ["default"]:
            raise ValueError("Only gateway may reach shared dependencies")
        if name != "gateway" and service["environment"] != env:
            raise ValueError("All test processes must use the same protected resource bindings")
    prefix = manifest["storage_prefix"]
    if not re.fullmatch(r"branch-[a-f0-9]{12}", prefix):
        raise ValueError("Dedicated object prefix required")
    if env.get("BRANCH_STORAGE_PREFIX") != prefix:
        raise ValueError("Object prefix mismatch")
    suffix = prefix.removeprefix("branch-")
    if shared != {
        **shared,
        "database": "branch_acceptance_" + suffix,
        "checkpoint": "branch_checkpoint_" + suffix,
        "user": "branch_test_" + suffix,
    }:
        raise ValueError("Batch database identity mismatch")
    checkpoint = make_url(env["INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN"])
    if (
        checkpoint.database != shared["checkpoint"]
        or checkpoint.username != shared["user"]
        or checkpoint.host != "gateway"
        or checkpoint.port != 15433
    ):
        raise ValueError("Dedicated checkpoint binding required")
    expected = {
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ENDPOINT_URL": "http://gateway:9000",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ORIGINALS_BUCKET": prefix + "-originals",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_RENDERED_BUCKET": prefix + "-rendered",
        "INVOICE_INTELLIGENCE_OBJECT_STORAGE_DERIVED_TEXT_BUCKET": prefix + "-text",
        "INVOICE_INTELLIGENCE_MEMORY_GOLD_BUCKET": prefix + "-gold",
        "INVOICE_INTELLIGENCE_MILVUS_URI": "http://gateway:19530",
        "INVOICE_INTELLIGENCE_MILVUS_COLLECTION_PREFIX": "reuse_" + suffix + "_examples",
        "INVOICE_INTELLIGENCE_MILVUS_ALIAS": "reuse_" + suffix + "_examples_current",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_COLLECTION_PREFIX": "reuse_"
        + suffix
        + "_fields",
        "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_ALIAS": "reuse_" + suffix + "_fields_current",
    }
    if any(env.get(key) != value for key, value in expected.items()):
        raise ValueError("Protected object/index namespace mismatch")
    gateway = config["services"]["gateway"]
    transport = manifest.get("database_transport", "local")
    if transport not in {"local", "hybrid"}:
        raise ValueError("Unknown database transport")
    expected_gateway = {
        "BRANCH_API_HOST": manifest["project"] + "-api-1",
        "BRANCH_DB_HOST": ("database-tunnel" if transport == "hybrid"
                           else "invoice-intelligence-postgres-1"),
        "BRANCH_AUTH_HOST": "invoice-intelligence-keycloak-1",
        "BRANCH_STORAGE_PREFIX": prefix,
    }
    if transport == "hybrid":
        expected_gateway["BRANCH_DB_TRANSPORT"] = "hybrid"
    if gateway["environment"] != expected_gateway or gateway["networks"] != ["default", "shared"]:
        raise ValueError("Fixed gateway protection required")
    if env["INVOICE_INTELLIGENCE_QWEN_API_KEY"] != "synthetic-isolated-not-a-provider-key":
        raise ValueError("Real inference credentials forbidden")
    for key in (
        "INVOICE_INTELLIGENCE_QWEN_COMPATIBLE_BASE_URL",
        "INVOICE_INTELLIGENCE_OCR_BASE_URL",
        "INVOICE_INTELLIGENCE_LOCAL_EMBEDDING_BASE_URL",
        "INVOICE_INTELLIGENCE_LOCAL_RERANK_BASE_URL",
    ):
        from urllib.parse import urlparse

        if urlparse(env[key]).hostname != "stub":
            raise ValueError("Inference must use local deterministic stub")


def create_database(container, database, user, password=None, *, adapter=None):
    validate_database(database)
    if not re.fullmatch(r"branch_test_[a-f0-9]{12}", user):
        raise ValueError("Only dedicated test roles are allowed")
    if adapter is not None:
        kinds = {"invoice-intelligence-postgres-1": "business",
                 "invoice-intelligence-postgres-checkpoint-1": "checkpoint"}
        if container not in kinds:
            raise ValueError("Unknown project database selector")
        return adapter.create_database(kinds[container], database, user, password)
    principals = {
        "invoice-intelligence-postgres-1": ("invoice_intelligence", "invoice_intelligence"),
        "invoice-intelligence-postgres-checkpoint-1": ("invoice_checkpoint", "invoice_checkpoints"),
    }
    admin, existing = principals[container]
    # 不覆盖、不清空已有数据库；重复执行必须选择新的批次。
    sql = ""
    if password is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", password):
            raise ValueError("Invalid generated test credential")
        sql += f"CREATE ROLE {user} LOGIN PASSWORD '{password}';\n"
    sql += f"CREATE DATABASE {database} OWNER {user};\n"
    command(
        [
            "docker",
            "exec",
            "-i",
            container,
            "psql",
            "-U",
            admin,
            "-d",
            existing,
            "-v",
            "ON_ERROR_STOP=1",
        ],
        input=sql,
    )
    if database.startswith("branch_acceptance_"):
        # vector不是trusted extension；只由现有管理员在刚创建的空测试库安装，
        # 测试角色保持非超级用户，不改变开发业务库或现有角色权限。
        command(
            [
                "docker",
                "exec",
                container,
                "psql",
                "-U",
                admin,
                "-d",
                database,
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE EXTENSION IF NOT EXISTS vector",
            ]
        )


@contextmanager
def auth_admin():
    client = httpx.Client(timeout=20, trust_env=False)
    response = client.post(
        "http://127.0.0.1:18080/realms/master/protocol/openid-connect/token",
        data={
            "client_id": "admin-cli",
            "grant_type": "password",
            "username": "admin",
            "password": (ROOT / "secrets/keycloak_admin_password.txt")
            .read_text(encoding="utf-8")
            .strip(),
        },
    )
    if response.status_code != 200:
        client.close()
        raise RuntimeError("TestRealmAdministrationUnavailable")
    client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
    try:
        yield client
    finally:
        client.close()


def prepare(*, hybrid_pgpass=None, test_image=None):
    identity = datetime.now(UTC).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
    project = "branch-acceptance-reuse-" + identity
    folder = OUTPUT / identity
    folder.mkdir(parents=True, exist_ok=False)
    (folder / "evidence").mkdir()
    hybrid = hybrid_pgpass is not None
    write_json(folder / "original-before.json", baseline(detached_probe=True) if hybrid else baseline())
    original = original_inventory(require_api=False) if hybrid else original_inventory()
    image = test_image if hybrid else next(r["image"] for r in original if r["name"] == "/invoice-intelligence-api-1")
    suffix = secrets.token_hex(6)
    database, checkpoint, user = (
        "branch_acceptance_" + suffix,
        "branch_checkpoint_" + suffix,
        "branch_test_" + suffix,
    )
    credentials = create_secrets()
    adapter = hybrid_adapter(folder, suffix, hybrid_pgpass) if hybrid else None
    create_database("invoice-intelligence-postgres-1", database, user, credentials["business"], adapter=adapter)
    create_database(
        "invoice-intelligence-postgres-checkpoint-1", checkpoint, user, credentials["checkpoint"], adapter=adapter
    )
    ports = {name: port() for name in ("api", "stub", "frontend", "db", "checkpoint")}
    ports["auth"] = 18080
    accounts = create_accounts()
    config = compose_config(project, folder, image, ports, credentials)
    kept = {"api", "migration", "stub", "gateway", *WORKERS}
    config["services"] = {k: v for k, v in config["services"].items() if k in kept}
    config["volumes"] = {}
    config["networks"] = {
        "default": {"internal": True},
        "shared": {"external": True, "name": "invoice-intelligence_default"},
    }
    prefix = "branch-" + suffix
    env = config["services"]["api"]["environment"]
    env.update(
        {
            "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL": URL.create(
                "postgresql+psycopg", user, credentials["business"], "gateway", 15432, database
            ).render_as_string(hide_password=False),
            "INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN": URL.create(
                "postgresql", user, credentials["checkpoint"], "gateway", 15433, checkpoint
            ).render_as_string(hide_password=False),
            "INVOICE_INTELLIGENCE_OIDC_JWKS_URL": f"http://gateway:8080/realms/{project}/protocol/openid-connect/certs",
            "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ENDPOINT_URL": "http://gateway:9000",
            "INVOICE_INTELLIGENCE_OBJECT_STORAGE_SECRET_KEY": (
                ROOT / "secrets/minio_root_password.txt"
            )
            .read_text(encoding="utf-8")
            .strip(),
            "INVOICE_INTELLIGENCE_OBJECT_STORAGE_ORIGINALS_BUCKET": prefix + "-originals",
            "INVOICE_INTELLIGENCE_OBJECT_STORAGE_RENDERED_BUCKET": prefix + "-rendered",
            "INVOICE_INTELLIGENCE_OBJECT_STORAGE_DERIVED_TEXT_BUCKET": prefix + "-text",
            "INVOICE_INTELLIGENCE_MEMORY_GOLD_BUCKET": prefix + "-gold",
            "INVOICE_INTELLIGENCE_MILVUS_URI": "http://gateway:19530",
            "INVOICE_INTELLIGENCE_MILVUS_COLLECTION_PREFIX": "reuse_" + suffix + "_examples",
            "INVOICE_INTELLIGENCE_MILVUS_ALIAS": "reuse_" + suffix + "_examples_current",
            "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_COLLECTION_PREFIX": "reuse_"
            + suffix
            + "_fields",
            "INVOICE_INTELLIGENCE_FIELD_SEMANTIC_INDEX_ALIAS": "reuse_"
            + suffix
            + "_fields_current",
            "BRANCH_STORAGE_PREFIX": prefix,
        }
    )
    storage = json.loads(command(["docker", "inspect", "invoice-intelligence-object-storage-1"]))[0]
    storage_env = dict(value.split("=", 1) for value in storage["Config"]["Env"] if "=" in value)
    env["INVOICE_INTELLIGENCE_OBJECT_STORAGE_ACCESS_KEY"] = storage_env["MINIO_ROOT_USER"]
    gateway = config["services"]["gateway"]
    gateway["networks"] = ["default", "shared"]
    gateway["ports"] = [
        f"127.0.0.1:{ports['api']}:8000",
        f"127.0.0.1:{ports['stub']}:8070",
        f"127.0.0.1:{ports['db']}:15432",
        f"127.0.0.1:{ports['checkpoint']}:15433",
    ]
    gateway["environment"] = {
        "BRANCH_API_HOST": project + "-api-1",
        "BRANCH_DB_HOST": "invoice-intelligence-postgres-1",
        "BRANCH_AUTH_HOST": "invoice-intelligence-keycloak-1",
        "BRANCH_STORAGE_PREFIX": prefix,
    }
    for service in config["services"].values():
        service["restart"] = "no"
        # 仅Gateway可访问共享网络，应用不能直连外部Provider。
        if service is not gateway:
            service["networks"] = ["default"]
    if hybrid:
        gateway["environment"].update(BRANCH_DB_HOST="database-tunnel", BRANCH_DB_TRANSPORT="hybrid")
    shutil.copytree(Path(__file__).parent, folder / "tools")
    from .tls import create_certificate

    create_certificate(folder / "tools")
    manifest = {
        "project": project,
        "image": image,
        "ports": ports,
        "original": original,
        "shared_database": {
            "user": user,
            "database": database,
            "checkpoint": checkpoint,
            "password": credentials["business"],
        },
        "storage_prefix": prefix,
        "build_fingerprint": fingerprint(),
        "original_pause_started": False,
    }
    if hybrid:
        manifest["database_transport"] = "hybrid"
        adapter.validate_restore_environment(manifest, config)
    write_json(folder / "manifest.json", manifest)
    validate_shared_config(config, manifest)
    write_json(folder / "compose.json", config)
    write_json(folder / "accounts.json", accounts)
    realm = realm_config(project, ports, accounts)
    realm.setdefault("attributes", {})["frontendUrl"] = "http://127.0.0.1:18080"
    write_json(folder / "realm.json", realm)
    with auth_admin() as client:
        response = client.post("http://127.0.0.1:18080/admin/realms", json=realm, timeout=180)
        if response.status_code != 201:
            raise RuntimeError("FreshTestRealmRequired")
    return folder


def hybrid_adapter(folder, suffix, pgpass):
    from functools import partial
    from .postgres_transport import HybridPostgresAdapter, run_pg_operation

    return HybridPostgresAdapter(root=ROOT, batch_suffix=suffix, pgpass=pgpass,
        artifact_folder=folder, runner=partial(run_pg_operation, allow_runtime=True),
        execution_enabled=True)


def execute(folder, *, hybrid_pgpass=None):
    folder = validate_folder(folder, OUTPUT)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if not manifest.get("shared_database"):
        raise ValueError("Shared test manifest required")
    config = json.loads((folder / "compose.json").read_text(encoding="utf-8"))
    validate_shared_config(config, manifest)
    hybrid = manifest.get("database_transport") == "hybrid"
    if hybrid != (hybrid_pgpass is not None):
        raise ValueError("Prepared transport differs from requested transport")
    adapter = None
    if hybrid:
        adapter = hybrid_adapter(folder, manifest["storage_prefix"].removeprefix("branch-"), hybrid_pgpass)
        adapter.validate_restore_environment(manifest, config)
        adapter.require_execution()
    if manifest["build_fingerprint"] != fingerprint():
        raise RuntimeError("PreparedSourceChanged")
    before = json.loads((folder / "original-before.json").read_text(encoding="utf-8"))
    if before != (baseline(detached_probe=True) if hybrid else baseline()):
        raise RuntimeError("PreparedBaselineChanged")
    outcome = {
        "source_before": fingerprint(),
        "passed": False,
        "status": "running",
        "mode": "shared-middleware-isolated-data",
    }
    try:
        compose(folder, "up", "-d", "--no-deps", "--pull", "never", "gateway", "stub")
        wait_http(f"http://127.0.0.1:{manifest['ports']['stub']}/health")
        compose(folder, "run", "--rm", "--no-deps", "migration", timeout=180)
        compose(folder, "run", "--rm", "--no-deps", "api", "python", "/acceptance/provision.py")
        compose(folder, "up", "-d", "--no-deps", "api")
        wait_http(f"http://127.0.0.1:{manifest['ports']['api']}/api/v1/health")
        compose(folder, "up", "-d", "--no-deps", "extraction-worker", "invoice-segmentation-worker")
        from .scenarios import run

        run(folder, database_adapter=adapter)
        outcome["status"] = "passed"
    except BaseException as error:
        outcome.update(status="failed", error_type=type(error).__name__)
        raise
    finally:
        try:
            compose(folder, "stop", timeout=120)
            after = baseline(detached_probe=True) if hybrid else baseline()
            write_json(folder / "original-after.json", after)
            unchanged = baseline_matches(before, after)
            before_ids = {(r["id"], r["image"]) for r in manifest["original"]}
            inventory = original_inventory(require_api=False) if hybrid else original_inventory()
            after_ids = {(r["id"], r["image"]) for r in inventory}
            outcome["original_restored"] = unchanged and before_ids == after_ids
        finally:
            outcome["source_after"] = fingerprint()
            outcome["source_changed"] = outcome["source_before"] != outcome["source_after"]
            scenarios = (
                json.loads((folder / "scenario-report.json").read_text(encoding="utf-8"))
                if (folder / "scenario-report.json").exists()
                else {}
            )
            outcome["scenario_passed"] = complete_cases(scenarios)
            outcome["required_cases"] = sorted(REQUIRED_CASES)
            outcome["passed"] = (
                outcome["status"] == "passed"
                and outcome.get("original_restored") is True
                and outcome["scenario_passed"]
                and not outcome["source_changed"]
            )
            outcome["business_acceptance_passed"] = False
            outcome["production_acceptance_passed"] = False
            write_json(folder / "report.json", outcome)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--hybrid-pgpass", type=Path)
    parser.add_argument("--test-image", help="当前源码构建的隔离镜像标签")
    args = parser.parse_args()
    preflight = inspect_shared_dependencies()
    if args.hybrid_pgpass and preflight["topology"] == "hybrid" and not args.preflight_only:
        # 独立只读探针替代原API；其余依赖、归属和手动启停检查仍然生效。
        pending = set(preflight["blockers"]) - {"hybrid_adapter_required", "dependency_not_ready:api"}
        if not pending:
            if not args.test_image or not re.fullmatch(r"invoice-intelligence-c5:[a-z0-9-]+", args.test_image):
                raise ValueError("Dedicated C5 image required")
            args.test_image = command(["docker", "image", "inspect", "--format", "{{.Id}}", args.test_image])
            preflight["can_prepare"] = True
    elif args.hybrid_pgpass and not args.preflight_only:
        raise ValueError("Expected verified hybrid topology")
    if args.preflight_only or not preflight["can_prepare"]:
        print(json.dumps({"preflight": preflight}, ensure_ascii=False), flush=True)
        return 0 if preflight["can_prepare"] else 2
    from .protection import exclusive_run

    with exclusive_run(OUTPUT / "active.lock", args.folder or OUTPUT):
        folder = args.folder or prepare(hybrid_pgpass=args.hybrid_pgpass, test_image=args.test_image)
        print(json.dumps({"artifact_folder": str(folder)}), flush=True)
        if not args.prepare_only:
            execute(folder, hybrid_pgpass=args.hybrid_pgpass)


if __name__ == "__main__":
    raise SystemExit(main())
