"""复用当前PG／MinIO／OIDC，恢复仅进入新测试库及本批次合成对象。"""

import hashlib
import json
import subprocess

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, make_url

from .backup_cases import snapshot
from .controller import command, compose, wait_http
from .environment import WORKERS, realm_config, write_json
from .shared_controller import auth_admin, create_database, validate_database


def backup_restore(s, *, database_adapter=None):
    manifest = s.manifest
    shared = manifest["shared_database"]
    if manifest.get("database_transport", "local") != "local" and database_adapter is None:
        raise ValueError("Explicit database adapter required for non-local restore")
    if database_adapter is not None:
        database_adapter.validate_shared(shared, artifact_folder=s.folder)
        database_adapter.require_execution()
    config = json.loads((s.folder / "compose.json").read_text(encoding="utf-8"))
    if database_adapter is not None:
        database_adapter.validate_restore_environment(manifest, config)
    env = config["services"]["api"]["environment"]
    output = s.folder / "backup"
    output.mkdir(exist_ok=False)
    compose(s.folder, "stop", "api", *WORKERS, timeout=120)
    details = []
    restored_names = {}
    for name, container, admin, driver, endpoint, password in (
        (
            shared["database"],
            "invoice-intelligence-postgres-1",
            "invoice_intelligence",
            "postgresql+psycopg",
            s.manifest["ports"]["db"],
            shared["password"],
        ),
        (
            shared["checkpoint"],
            "invoice-intelligence-postgres-checkpoint-1",
            "invoice_checkpoint",
            "postgresql+psycopg",
            s.manifest["ports"]["checkpoint"],
            make_url(env["INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN"]).password,
        ),
    ):
        validate_database(name)
        restored = validate_database(name + "_restore")
        source_engine = create_engine(
            URL.create(driver, shared["user"], password, "127.0.0.1", endpoint, name)
        )
        before = snapshot(source_engine)
        source_engine.dispose()
        archive = output / (name + ".dump")
        if database_adapter is not None:
            kind = "business" if name == shared["database"] else "checkpoint"
            database_adapter.dump(kind, name, archive)
            create_database(container, restored, shared["user"], adapter=database_adapter)
            database_adapter.restore(kind, restored, archive)
        else:
            with archive.open("xb") as stream:
                result = subprocess.run(
                    ["docker", "exec", container, "pg_dump", "-U", admin, "-Fc", name],
                    stdout=stream,
                    stderr=subprocess.PIPE,
                    timeout=120,
                )
            if result.returncode:
                raise RuntimeError("SyntheticDatabaseDumpFailed")
            create_database(container, restored, shared["user"])
            with archive.open("rb") as stream:
                result = subprocess.run(
                    [
                        "docker", "exec", "-i", container, "pg_restore", "-U", admin,
                        "--no-owner", "--no-comments", "--role", shared["user"], "-d", restored,
                    ],
                    stdin=stream,
                    capture_output=True,
                    timeout=120,
                )
            if result.returncode:
                raise RuntimeError("SyntheticDatabaseRestoreFailed")
        restored_engine = create_engine(
            URL.create(driver, shared["user"], password, "127.0.0.1", endpoint, restored)
        )
        after = snapshot(restored_engine)
        restored_engine.dispose()
        assert before == after
        restored_names[name] = restored
        details.append(
            {
                "database": name,
                "restored": restored,
                "tables": len(before),
                "snapshot": before,
                "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            }
        )
    object_result = compose(
        s.folder,
        "run",
        "--rm",
        "--no-deps",
        "api",
        "python",
        "/acceptance/shared_objects.py",
        timeout=180,
    )
    objects = json.loads(
        next(
            line
            for line in object_result.splitlines()
            if line.startswith('{"object_restore_passed"')
        )
    )
    restored_realm = manifest["project"] + "-restore"
    realm = realm_config(restored_realm, manifest["ports"], s.accounts)
    realm.setdefault("attributes", {})["frontendUrl"] = "http://127.0.0.1:18080"
    with auth_admin() as client:
        response = client.post("http://127.0.0.1:18080/admin/realms", json=realm, timeout=180)
        if response.status_code != 201:
            raise RuntimeError("FreshRestoreRealmRequired")
    clone = json.loads(json.dumps(config))
    clone_env = clone["services"]["api"]["environment"]
    for key in (
        "INVOICE_INTELLIGENCE_BUSINESS_DATABASE_URL",
        "INVOICE_INTELLIGENCE_POSTGRES_CHECKPOINT_DSN",
    ):
        url = make_url(clone_env[key])
        clone_env[key] = url.set(database=restored_names[url.database]).render_as_string(
            hide_password=False
        )
    clone_env["INVOICE_INTELLIGENCE_OIDC_ISSUER"] = (
        f"http://127.0.0.1:18080/realms/{restored_realm}"
    )
    clone_env["INVOICE_INTELLIGENCE_OIDC_JWKS_URL"] = (
        f"http://gateway:8080/realms/{restored_realm}/protocol/openid-connect/certs"
    )
    override = s.folder / "restore-compose.json"
    write_json(override, clone)
    prefix = ["docker", "compose", "-p", manifest["project"], "-f", override]
    rebuilt = command(
        [*prefix, "run", "--rm", "--no-deps", "api", "python", "/acceptance/rebuild.py"],
        timeout=240,
        log=output / "rebuild.log",
    )
    command([*prefix, "up", "-d", "--no-deps", "api"], timeout=120, log=output / "api.log")
    wait_http(s.base + "/api/v1/health")
    s.auth = f"http://127.0.0.1:18080/realms/{restored_realm}"
    s.tokens.clear()
    before_calls = s.http.get(s.stub + "/__stats").json()["counts"]
    for _ in range(3):
        saved = s.call("GET", "/api/v1/runs/" + s.refs["reviewed"]["run_id"])
        assert saved["status"] == "completed"
    s.call("GET", "/api/v1/runs/" + s.refs["reviewed"]["run_id"], actor="b-admin", expected=(404,))
    assert before_calls == s.http.get(s.stub + "/__stats").json()["counts"]
    write_json(
        output / "report.json",
        {
            "passed": True,
            "databases": details,
            "objects": objects,
            "auth_roundtrip": True,
            "index_rebuild_output": rebuilt.splitlines()[-1],
            "reads_do_not_reexecute": True,
            "scope": "synthetic-namespace-only",
        },
    )
    s.refs["backup_restored"] = True
