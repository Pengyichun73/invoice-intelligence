"""复用既有SSH转发的PG管理适配器；默认只计划，不执行容器命令。"""

import hashlib
import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class TransportError(RuntimeError):
    """仅暴露固定错误码，禁止转发SQL或进程原始输出。"""


@dataclass(frozen=True)
class PgOperation:
    action: str
    kind: str
    database: str
    argv: tuple[str, ...]
    timeout_seconds: int = 120
    stdin_text: str | None = field(default=None, repr=False)
    stdin_path: Path | None = field(default=None, repr=False)
    stdout_path: Path | None = field(default=None, repr=False)

    def public_summary(self):
        return {
            "action": self.action,
            "kind": self.kind,
            "database": self.database,
            "timeout_seconds": self.timeout_seconds,
            "executed": False,
        }


def run_pg_operation(operation: PgOperation, *, allow_runtime: bool = False):
    """只有显式授权后才可作为runner使用；本轮测试不调用此函数执行命令。"""
    if not allow_runtime:
        raise TransportError("execution_not_authorized")
    source = destination = None
    try:
        source = operation.stdin_path.open("rb") if operation.stdin_path else None
        destination = operation.stdout_path.open("xb") if operation.stdout_path else None
        result = subprocess.run(
            operation.argv,
            input=operation.stdin_text.encode() if operation.stdin_text else None,
            stdin=source,
            stdout=destination or subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=operation.timeout_seconds,
            check=False,
        )
        if result.returncode:
            raise TransportError("database_operation_failed")
    except subprocess.TimeoutExpired:
        raise TransportError("database_result_unknown") from None
    except OSError:
        raise TransportError("database_process_unavailable") from None
    finally:
        if source:
            source.close()
        if destination:
            destination.close()


class HybridPostgresAdapter:
    """只管理当前批次两库，身份库继续由独立Realm备份流程处理。"""

    def __init__(
        self,
        *,
        root: Path,
        batch_suffix: str,
        pgpass: Path,
        artifact_folder: Path,
        runner: Callable[[PgOperation], None] | None = None,
        execution_enabled=False,
    ):
        if not re.fullmatch(r"[a-f0-9]{12}", batch_suffix):
            raise TransportError("batch_namespace_invalid")
        self.root = Path(root).resolve()
        self.suffix = batch_suffix
        self.pgpass = Path(pgpass).resolve()
        if not any(
            self.pgpass.is_relative_to(self.root / folder) for folder in ("secrets", ".data")
        ):
            raise TransportError("credential_path_outside_private_scope")
        self.artifact_folder = Path(artifact_folder).resolve()
        if not self.artifact_folder.is_relative_to(self.root / "artifacts/branch-acceptance"):
            raise TransportError("artifact_folder_outside_scope")
        self.runner, self.enabled = runner, execution_enabled
        self.created = set()

    def validate_shared(self, shared, *, artifact_folder=None):
        if (
            shared.get("database") != self._source("business")
            or shared.get("checkpoint") != self._source("checkpoint")
            or shared.get("user") != self._user()
        ):
            raise TransportError("shared_batch_binding_mismatch")
        if artifact_folder is not None and Path(artifact_folder).resolve() != self.artifact_folder:
            raise TransportError("shared_artifact_folder_mismatch")

    def require_execution(self):
        if not self.enabled or self.runner is None:
            raise TransportError("execution_not_authorized")
        if not self.pgpass.is_file():
            raise TransportError("credential_file_unavailable")

    def validate_restore_environment(self, manifest, config):
        """快照、dump和restore必须绑定同一网关；在任何停服前校验。"""
        from .environment import validate_project
        from .shared_controller import validate_shared_config

        gateway = config.get("services", {}).get("gateway", {})
        env = gateway.get("environment", {})
        if (
            env.get("BRANCH_DB_TRANSPORT") != "hybrid"
            or env.get("BRANCH_DB_HOST") != "database-tunnel"
        ):
            raise TransportError("hybrid_gateway_binding_invalid")
        try:
            if manifest.get("database_transport") != "hybrid":
                raise ValueError("Explicit hybrid manifest required")
            validate_project(manifest["project"])
            validate_shared_config(config, manifest)
            app_env = config["services"]["api"]["environment"]
            for key, expected_port in (
                ("BUSINESS_DATABASE_URL", 15432),
                ("POSTGRES_CHECKPOINT_DSN", 15433),
            ):
                url = make_url(app_env["INVOICE_INTELLIGENCE_" + key])
                if (
                    url.drivername not in {"postgresql", "postgresql+psycopg"}
                    or url.query
                    or url.port != expected_port
                ):
                    raise ValueError("Fixed application database endpoint required")
            ports = manifest["ports"]
            selected = [ports[name] for name in ("api", "stub", "db", "checkpoint")]
            if any(
                type(value) is not int or not 1024 <= value <= 65535 for value in selected
            ) or len(set(selected)) != len(selected):
                raise ValueError("Unique bounded host ports required")
            expected = {
                f"127.0.0.1:{ports[name]}:{target}"
                for name, target in (
                    ("api", 8000),
                    ("stub", 8070),
                    ("db", 15432),
                    ("checkpoint", 15433),
                )
            }
            if set(gateway.get("ports", ())) != expected:
                raise ValueError("Gateway published port binding mismatch")
        except (ArgumentError, KeyError, TypeError, ValueError):
            raise TransportError("hybrid_runtime_binding_invalid") from None

    def _source(self, kind):
        if kind not in {"business", "checkpoint"}:
            raise TransportError("database_kind_invalid")
        return ("branch_acceptance_" if kind == "business" else "branch_checkpoint_") + self.suffix

    def _user(self):
        return "branch_test_" + self.suffix

    def _database(self, kind, database):
        if database not in {self._source(kind), self._source(kind) + "_restore"}:
            raise TransportError("database_outside_owned_batch")

    def _archive_path(self, path):
        path = Path(path).resolve()
        if not path.is_relative_to(self.artifact_folder):
            raise TransportError("archive_outside_batch_artifacts")
        return path

    @staticmethod
    def _archive_digest(path):
        if path.stat().st_size > 64 * 1024**2:
            raise TransportError("archive_resource_limit")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            if stream.read(5) != b"PGDMP":
                raise TransportError("archive_format_invalid")
            stream.seek(0)
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def _argv(self, kind, database, program):
        self._database(kind, database)
        port, admin = (
            (5432, "invoice_intelligence") if kind == "business" else (5433, "invoice_checkpoint")
        )
        return (
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--restart",
            "no",
            "--network",
            "invoice-intelligence_default",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--memory",
            "128m",
            "--pids-limit",
            "32",
            "-i",
            "--tmpfs",
            "/run/pg:rw,noexec,nosuid,size=1m",
            "--env",
            "PGPASSFILE=/run/pg/pgpass",
            "--mount",
            f"type=bind,source={self.pgpass},target=/run/secrets/pgpass,readonly",
            "postgres:16-alpine",
            "sh",
            "-c",
            'umask 077; cp /run/secrets/pgpass /run/pg/pgpass && exec "$@"',
            "pg-client",
            program,
            "--no-password",
            "-h",
            "database-tunnel",
            "-p",
            str(port),
            "-U",
            admin,
        )

    def plan_create(self, kind, database, user, password=None):
        self._database(kind, database)
        if user != self._user() or (
            password is not None and not re.fullmatch(r"[A-Za-z0-9_-]{20,80}", password)
        ):
            raise TransportError("test_principal_invalid")
        original = "invoice_intelligence" if kind == "business" else "invoice_checkpoints"
        sql = f"CREATE ROLE {user} LOGIN PASSWORD '{password}';\n" if password else ""
        sql += f"CREATE DATABASE {database} OWNER {user};\n"
        return PgOperation(
            "create",
            kind,
            database,
            self._argv(kind, database, "psql")
            + (
                "--no-psqlrc",
                "-v",
                "ON_ERROR_STOP=1",
                "-d",
                original,
            ),
            stdin_text=sql,
        )

    def _execute(self, operation):
        self.require_execution()
        try:
            self.runner(operation)
        except (TimeoutError, subprocess.TimeoutExpired):
            raise TransportError("database_result_unknown") from None
        except TransportError:
            raise
        except Exception:
            raise TransportError("database_operation_failed") from None

    def create_database(self, kind, database, user, password=None):
        operation = self.plan_create(kind, database, user, password)
        self._execute(operation)
        # 不重复CREATE、不补偿DROP；超时／部分成功由授权执行者读回确认。
        if kind == "business":
            self._execute(
                PgOperation(
                    "extension",
                    kind,
                    database,
                    self._argv(kind, database, "psql")
                    + (
                        "--no-psqlrc",
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-d",
                        database,
                    ),
                    stdin_text="CREATE EXTENSION IF NOT EXISTS vector;\n",
                )
            )
        self.created.add((kind, database))

    def dump(self, kind, database, archive):
        self._database(kind, database)
        if database != self._source(kind):
            raise TransportError("dump_source_binding_invalid")
        archive = self._archive_path(archive)
        metadata = archive.with_suffix(archive.suffix + ".json")
        if archive.exists() or metadata.exists():
            raise TransportError("archive_already_exists")
        self._execute(
            PgOperation(
                "dump",
                kind,
                database,
                self._argv(kind, database, "pg_dump")
                + (
                    "-Fc",
                    "-d",
                    database,
                ),
                stdout_path=archive,
            )
        )
        if not archive.is_file():
            raise TransportError("archive_format_invalid")
        binding = {
            "kind": kind,
            "database": database,
            "user": self._user(),
            "sha256": self._archive_digest(archive),
        }
        with metadata.open("x", encoding="utf-8") as stream:
            json.dump(binding, stream, sort_keys=True)

    def restore(self, kind, database, archive):
        self._database(kind, database)
        if database != self._source(kind) + "_restore" or (kind, database) not in self.created:
            raise TransportError("fresh_restore_target_required")
        archive = self._archive_path(archive)
        try:
            binding = json.loads(
                archive.with_suffix(archive.suffix + ".json").read_text(encoding="utf-8")
            )
            if binding != {
                "kind": kind,
                "database": self._source(kind),
                "user": self._user(),
                "sha256": self._archive_digest(archive),
            }:
                raise ValueError("binding mismatch")
        except (OSError, ValueError, TransportError):
            raise TransportError("archive_binding_invalid") from None
        # 尝试后无论成功／超时均不能自动重放；需要重新核对目标状态。
        self.created.remove((kind, database))
        self._execute(
            PgOperation(
                "restore",
                kind,
                database,
                self._argv(kind, database, "pg_restore")
                + (
                    "--exit-on-error",
                    "--single-transaction",
                    "--no-owner",
                    "--no-comments",
                    "--role",
                    self._user(),
                    "-d",
                    database,
                ),
                stdin_path=archive,
            )
        )
