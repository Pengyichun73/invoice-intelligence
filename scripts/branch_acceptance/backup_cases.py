"""离线一致副本仅恢复到全新project，禁止clean和覆盖任何已有卷。"""

import hashlib
import json
import shutil
import subprocess
import time

from sqlalchemy import MetaData, select

from .controller import command, compose, port, wait_http
from .controlplane_cases import engine_for
from .environment import new_restore_folder, validate_project, write_json
from .scenarios import Session


def snapshot(engine):
    metadata = MetaData()
    metadata.reflect(bind=engine)
    result = {}
    with engine.connect() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        for table in metadata.sorted_tables:
            rows = connection.execute(select(table)).mappings()
            content = sorted(json.dumps(dict(row), sort_keys=True, default=str) for row in rows)
            result[table.name] = {
                "count": len(content),
                "digest": hashlib.sha256("\n".join(content).encode()).hexdigest(),
            }
    return result


def container(folder, service):
    identity = compose(folder, "ps", "-a", "-q", service).strip()
    if not identity or "\n" in identity:
        raise RuntimeError("UniqueIsolatedContainerRequired")
    expected = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["project"]
    actual = command(
        [
            "docker",
            "inspect",
            "--format",
            '{{index .Config.Labels "com.docker.compose.project"}}',
            identity,
        ]
    )
    if actual != validate_project(expected):
        raise RuntimeError("IsolatedContainerOwnershipChanged")
    return identity


def backup_restore(s):
    from .environment import WORKERS

    project = validate_project(s.manifest["project"] + "-restore")
    destination = new_restore_folder(s.folder / "restore")
    archive = s.folder / "backup"
    archive.mkdir()
    output = compose(
        s.folder,
        "exec",
        "-T",
        "api",
        "python",
        "/acceptance/probe.py",
        "checkpoint",
        "--run-id",
        s.refs["reviewed"]["run_id"],
    )
    checkpoint = json.loads(
        next(line for line in output.splitlines() if line.startswith('{"checkpoint_digest"'))
    )
    compose(s.folder, "stop", "api", *WORKERS, timeout=120)
    engine = engine_for(s)
    expected = snapshot(engine)
    engine.dispose()
    write_json(archive / "business-snapshot.json", expected)
    hashes = {}
    for service, database in (
        ("postgres", "branch_acceptance"),
        ("postgres-checkpoint", "branch_checkpoint"),
        ("postgres-auth", "branch_auth"),
    ):
        target = archive / (service + ".dump")
        with target.open("wb") as stream:
            result = subprocess.run(
                [
                    "docker",
                    "exec",
                    container(s.folder, service),
                    "pg_dump",
                    "-U",
                    "branch",
                    "-Fc",
                    database,
                ],
                stdout=stream,
                stderr=subprocess.PIPE,
            )
        if result.returncode:
            raise RuntimeError("IsolatedBackupFailed:" + service)
        hashes[target.name] = hashlib.sha256(target.read_bytes()).hexdigest()
    compose(s.folder, "stop", "keycloak", "milvus", "etcd", "object-storage")
    for service, path in (
        ("object-storage", "/data"),
        ("milvus", "/var/lib/milvus"),
        ("etcd", "/etcd"),
    ):
        target = archive / service
        target.mkdir()
        command(
            ["docker", "cp", container(s.folder, service) + ":" + path + "/.", str(target)],
            timeout=180,
        )
        for file in target.rglob("*"):
            if file.is_file():
                hashes[file.relative_to(archive).as_posix()] = hashlib.sha256(
                    file.read_bytes()
                ).hexdigest()
    write_json(
        archive / "manifest.json",
        {"project": s.manifest["project"], "private_synthetic_only": True, "sha256": hashes},
    )
    # 在创建任何恢复容器之前复核全部归档。
    assert all(
        hashlib.sha256((archive / name).read_bytes()).hexdigest() == checksum
        for name, checksum in hashes.items()
    )
    config = json.loads((s.folder / "compose.json").read_text(encoding="utf-8"))
    config["name"] = project
    ports = {name: port() for name in s.manifest["ports"]}
    ports["frontend"] = s.manifest["ports"]["frontend"]
    realm = s.manifest.get("realm", s.manifest["project"])
    for service in config["services"].values():
        env = service.get("environment", {})
        if "INVOICE_INTELLIGENCE_OIDC_ISSUER" in env:
            env["INVOICE_INTELLIGENCE_OIDC_ISSUER"] = (
                f"http://127.0.0.1:{ports['auth']}/realms/{realm}"
            )
        service["volumes"] = [
            value.replace(s.folder.resolve().as_posix(), destination.resolve().as_posix())
            for value in service.get("volumes", [])
        ]
    config["services"]["keycloak"]["environment"]["KC_HOSTNAME"] = (
        f"http://127.0.0.1:{ports['auth']}"
    )
    config["services"]["gateway"]["ports"] = [
        f"127.0.0.1:{ports['api']}:8000",
        f"127.0.0.1:{ports['auth']}:8080",
        f"127.0.0.1:{ports['stub']}:8070",
        f"127.0.0.1:{ports['db']}:15432",
    ]
    shutil.copytree(s.folder / "tools", destination / "tools")
    shutil.copyfile(s.folder / "realm.json", destination / "realm.json")
    shutil.copyfile(s.folder / "accounts.json", destination / "accounts.json")
    (destination / "evidence").mkdir()
    write_json(destination / "compose.json", config)
    write_json(
        destination / "manifest.json",
        {
            **s.manifest,
            "project": project,
            "realm": realm,
            "ports": ports,
            "original_pause_started": False,
        },
    )
    restored = Session(destination)
    try:
        compose(
            destination,
            "up",
            "-d",
            "--no-deps",
            "postgres",
            "postgres-checkpoint",
            "postgres-auth",
            "gateway",
        )
        for service, database in (
            ("postgres", "branch_acceptance"),
            ("postgres-checkpoint", "branch_checkpoint"),
            ("postgres-auth", "branch_auth"),
        ):
            identity = container(destination, service)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                result = subprocess.run(
                    ["docker", "exec", identity, "pg_isready", "-U", "branch", "-d", database],
                    capture_output=True,
                )
                if result.returncode == 0:
                    break
                time.sleep(1)
            count = command(
                [
                    "docker",
                    "exec",
                    identity,
                    "psql",
                    "-U",
                    "branch",
                    "-d",
                    database,
                    "-tAc",
                    "select count(*) from information_schema.tables where table_schema='public'",
                ]
            )
            if int(count) != 0:
                raise RuntimeError("RestoreDatabaseNotEmpty")
            with (archive / (service + ".dump")).open("rb") as stream:
                result = subprocess.run(
                    [
                        "docker",
                        "exec",
                        "-i",
                        identity,
                        "pg_restore",
                        "-U",
                        "branch",
                        "--exit-on-error",
                        "--no-owner",
                        "-d",
                        database,
                    ],
                    stdin=stream,
                capture_output=True,
                )
            if result.returncode:
                raise RuntimeError("IsolatedRestoreFailed:" + service)
        for service, path in (
            ("object-storage", "/data"),
            ("milvus", "/var/lib/milvus"),
            ("etcd", "/etcd"),
        ):
            compose(destination, "create", "--no-deps", service)
            command(
                [
                    "docker",
                    "cp",
                    str(archive / service) + "/.",
                    container(destination, service) + ":" + path,
                ],
                timeout=180,
            )
        engine = engine_for(restored)
        actual = snapshot(engine)
        engine.dispose()
        assert actual == expected, "RestoredBusinessFactsDiffer"
        compose(
            destination,
            "up",
            "-d",
            "--no-deps",
            "object-storage",
            "etcd",
            "milvus",
            "stub",
            "keycloak",
        )
        wait_http(restored.auth + "/.well-known/openid-configuration")
        wait_http(restored.stub + "/health")
        compose(
            destination,
            "up",
            "-d",
            "--no-deps",
            "api",
            "extraction-worker",
            "invoice-segmentation-worker",
        )
        wait_http(restored.base + "/api/v1/health")
        restored.call("GET", "/api/v1/ready")
        output = compose(
            destination,
            "exec",
            "-T",
            "api",
            "python",
            "/acceptance/probe.py",
            "checkpoint",
            "--run-id",
            s.refs["reviewed"]["run_id"],
        )
        restored_checkpoint = json.loads(
            next(line for line in output.splitlines() if line.startswith('{"checkpoint_digest"'))
        )
        assert restored_checkpoint == checkpoint
        binding = compose(
            destination, "exec", "-T", "api", "python", "/acceptance/probe.py", "binding"
        )
        assert '"memory_enabled": true' in binding
        for name in ("reviewed", "baseline"):
            result = restored.call("GET", "/api/v1/runs/" + s.refs[name]["run_id"])
            assert (
                result["status"] == s.call.__self__.refs[name]["status"]
                or name == "reviewed"
                and result["status"] == "completed"
            )
        output = compose(
            destination, "exec", "-T", "api", "python", "/acceptance/rebuild.py", timeout=180
        )
        rebuilt = json.loads(
            next(line for line in output.splitlines() if line.startswith('{"fields_rebuilt"'))
        )
        assert rebuilt["fields_rebuilt"] and rebuilt["active_preserved"]
        write_json(
            s.folder / "backup-restore-report.json",
            {
                "passed": True,
                "source_project": s.manifest["project"],
                "restore_project": project,
                "business_tables_equal": True,
                "checkpoint_equal": True,
                "published_binding_verified": True,
                "archive_checksum_count": len(hashes),
                "rebuild": rebuilt,
            },
        )
        s.refs["restored_project"] = project
    finally:
        restored.http.close()
        compose(destination, "stop", timeout=120)
