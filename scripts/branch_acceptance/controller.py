"""有限验收控制器；停启仅依据当前批次登记的容器ID。"""

import argparse
import hashlib
import importlib.util
import json
import shutil
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path

from .baseline import PROBE
from .environment import (
    IMAGES,
    compose_config,
    create_accounts,
    create_secrets,
    realm_config,
    validate_folder,
    validate_project,
    write_json,
)

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "artifacts/branch-acceptance"
STOP = ROOT / ".data/invoice-acceptance/20261127-010949-3a800473/state.json"


def command(args, *, log=None, timeout=180, input=None):
    result = subprocess.run(
        [str(x) for x in args],
        cwd=ROOT,
        input=input,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    if log:
        with Path(log).open("a", encoding="utf-8") as stream:
            stream.write(result.stdout + result.stderr + "\n")
    if result.returncode:
        raise RuntimeError(f"CommandFailed:{args[0]}:{result.returncode}")
    return result.stdout.strip()


def fingerprint():
    spec = importlib.util.spec_from_file_location(
        "acceptance_fingerprint", ROOT / "scripts/run-acceptance.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.fingerprint()


def port():
    with socket.socket() as stream:
        stream.bind(("127.0.0.1", 0))
        return stream.getsockname()[1]


def compose(folder, *args, timeout=180):
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    project = validate_project(manifest["project"])
    return command(
        ["docker", "compose", "-p", project, "-f", folder / "compose.json", *args],
        log=folder / ("compose-" + args[0] + ".log"),
        timeout=timeout,
    )


def original_inventory(*, require_api=True):
    ids = command(
        ["docker", "ps", "-q", "--filter", "label=com.docker.compose.project=invoice-intelligence"]
    ).splitlines()
    rows = []
    for identity in ids:
        raw = command(
            [
                "docker",
                "inspect",
                "--format",
                "{{json .Name}} {{json .Image}} {{json .Config.Image}}",
                identity,
            ]
        )
        name, image, tag = raw.split()
        rows.append(
            {
                "id": identity,
                "name": json.loads(name),
                "image": json.loads(image),
                "tag": json.loads(tag),
            }
        )
    if require_api and not any(x["name"] == "/invoice-intelligence-api-1" for x in rows):
        raise RuntimeError("OriginalRunningApiRequired")
    return rows


def verify_original_inventory(rows, inspect=None):
    if inspect is None:

        def inspect(identity):
            value = command(
                [
                    "docker",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "com.docker.compose.project"}} {{.Image}}',
                    identity,
                ]
            )
            return tuple(value.split())

    if not rows:
        raise ValueError("Original container inventory is empty")
    for row in rows:
        project, image = inspect(row["id"])
        if project != "invoice-intelligence" or image != row["image"]:
            raise ValueError("Original container ownership or image changed")


def baseline(*, detached_probe=False):
    prefix = (
        ["docker", "compose", "-f", "compose.invited-public.yml", "run", "--rm",
         "--no-deps", "--pull", "never", "-T", "api"]
        if detached_probe else ["docker", "exec", "invoice-intelligence-api-1"]
    )
    raw = command([*prefix, "python", "-c", PROBE], timeout=90)
    rows = [
        json.loads(line)["baseline"] for line in raw.splitlines() if line.startswith('{"baseline":')
    ]
    if len(rows) != 1:
        raise RuntimeError("BaselineUnavailable")
    stop_bytes = STOP.read_bytes()
    state = json.loads(stop_bytes)
    if state.get("submission_stopped") is not True:
        raise RuntimeError("OriginalExtractionStopRequired")
    counts = rows[0].get("extraction_work_items", {}).get("counts")
    if not isinstance(counts, dict):
        raise RuntimeError("OriginalQueueUnknown")
    for key, count in counts.items():
        if type(count) is not int or count < 0 or ":" not in key:
            raise RuntimeError("OriginalQueueUnknown")
        if count and key.rsplit(":", 1)[-1] not in {"done", "failed"}:
            raise RuntimeError("OriginalQueueNotDrained")
    return {"database": rows[0], "stop_digest": hashlib.sha256(stop_bytes).hexdigest()}


def wait_http(url, timeout=180):
    import httpx

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=3, trust_env=False)
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise RuntimeError("EndpointReadinessTimeout")


def baseline_matches(before, after):
    return before["stop_digest"] == after["stop_digest"] and all(
        after["database"].get(key) == value for key, value in before["database"].items()
    )


def restore(folder):
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    validate_project(manifest["project"])
    cleanup_error = None
    run_image = manifest.get("image")
    run_images = []
    if run_image:
        run_images.append(run_image)
        identity = run_image.rsplit(":", 1)[-1]
        run_images.append("invoice-branch-base:" + identity)
    try:
        if manifest.get("original_pause_started"):
            compose(folder, "down", "--volumes", "--remove-orphans", timeout=120)
    except BaseException as error:
        cleanup_error = error
    for image in run_images:
        try:
            command(["docker", "image", "inspect", "--format", "{{.Id}}", image])
        except BaseException:
            # 镜像已不存在时 inspect 失败是幂等场景，不改变清理结果。
            continue
        try:
            command(["docker", "image", "rm", image])
        except BaseException as error:
            cleanup_error = cleanup_error or error
    if not manifest.get("original_pause_started"):
        if cleanup_error is not None:
            raise cleanup_error
        return
    rows = manifest["original"]
    verify_original_inventory(rows)
    for row in rows:
        current = command(["docker", "inspect", "--format", "{{.Image}}", row["id"]])
        if current != row["image"]:
            raise RuntimeError("OriginalContainerImageChanged")
    dependencies = [
        x["id"]
        for x in rows
        if not any(
            name in x["name"] for name in ("-api-", "-worker-", "-admission-", "-reevaluation-")
        )
    ]
    applications = [x["id"] for x in rows if x["id"] not in dependencies]
    if dependencies:
        command(["docker", "start", *dependencies], log=folder / "restore-dependencies.log")
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if all(
            command(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
                    i,
                ]
            )
            in {"healthy", "running"}
            for i in dependencies
        ):
            break
        time.sleep(2)
    else:
        raise RuntimeError("OriginalDependenciesNotHealthy")
    if applications:
        command(["docker", "start", *applications], log=folder / "restore-applications.log")
    wait_http("http://127.0.0.1:8200/api/v1/health")
    after = baseline()
    write_json(folder / "original-after.json", after)
    before = json.loads((folder / "original-before.json").read_text(encoding="utf-8"))
    if not baseline_matches(before, after):
        raise RuntimeError("OriginalBusinessBaselineChanged")
    manifest["restored"] = True
    write_json(folder / "manifest.json", manifest)
    print(json.dumps({"stage": "original-restored", "business_unchanged": True}), flush=True)
    if cleanup_error is not None:
        raise cleanup_error


def prepare():
    identity = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    project = validate_project("branch-acceptance-" + identity)
    folder = validate_folder(OUTPUT / identity, OUTPUT)
    folder.mkdir(parents=True)
    (folder / "evidence").mkdir()
    original = original_inventory()
    before = baseline()
    write_json(folder / "original-before.json", before)
    app = next(row for row in original if row["name"] == "/invoice-intelligence-api-1")
    for image in IMAGES.values():
        command(["docker", "image", "inspect", "--format", "{{.Id}}", image])
    image = "invoice-branch-acceptance:" + identity.lower()
    base = "invoice-branch-base:" + identity.lower()
    command(["docker", "image", "tag", app["image"], base])
    builder = command(["docker", "context", "show"])
    command(
        [
            "docker",
            "buildx",
            "build",
            "--builder",
            builder,
            "--load",
            "--network=none",
            "--pull=false",
            "--build-arg",
            "BASE_IMAGE=" + base,
            "-f",
            "Dockerfile.application-update",
            "-t",
            image,
            ".",
        ],
        log=folder / "build.log",
        timeout=300,
    )
    manifest_program = """
import hashlib,json
from pathlib import Path
import invoice_intelligence
root=Path(invoice_intelligence.__file__).parent
result={}
for source in root.rglob('*.py'):
 result[source.relative_to(root).as_posix()]=hashlib.sha256(source.read_text(encoding='utf-8').encode()).hexdigest()
print(json.dumps(result))
"""
    actual = json.loads(
        command(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--entrypoint",
                "python",
                image,
                "-c",
                manifest_program,
            ]
        )
    )
    package = ROOT / "src/invoice_intelligence"
    expected = {
        file.relative_to(package).as_posix(): hashlib.sha256(
            file.read_text(encoding="utf-8").encode()
        ).hexdigest()
        for file in package.rglob("*.py")
    }
    if actual != expected:
        raise RuntimeError("IsolatedImageSourcesMismatch")
    write_json(folder / "installed-sources.json", actual)
    ports = {name: port() for name in ("api", "auth", "stub", "frontend", "db")}
    if len(set(ports.values())) != len(ports):
        raise RuntimeError("PortReservationCollision")
    credentials, accounts = create_secrets(), create_accounts()
    shutil.copytree(Path(__file__).parent, folder / "tools")
    from .tls import create_certificate

    create_certificate(folder / "tools")
    write_json(folder / "accounts.json", accounts)
    write_json(folder / "realm.json", realm_config(project, ports, accounts))
    write_json(folder / "compose.json", compose_config(project, folder, image, ports, credentials))
    manifest = {
        "version": 1,
        "project": project,
        "image": image,
        "ports": ports,
        "original": original,
        "original_pause_started": False,
        "restored": False,
        "build_fingerprint": fingerprint(),
        "source_files": len(actual),
        "image_sources_match": True,
    }
    write_json(folder / "manifest.json", manifest)
    command(
        ["docker", "compose", "-p", project, "-f", folder / "compose.json", "config", "--quiet"]
    )
    compose(
        folder,
        "run",
        "--rm",
        "--no-deps",
        "api",
        "python",
        "-c",
        "from invoice_intelligence.config.settings import get_settings;"
        "get_settings();print('isolated_settings_valid')",
    )
    return folder


def execute(folder, *, diagnostic=False, browser_only=False):
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if not baseline_matches(
        json.loads((folder / "original-before.json").read_text(encoding="utf-8")), baseline()
    ):
        raise RuntimeError("OriginalBaselineDriftBeforePause")
    shutil.copytree(Path(__file__).parent, folder / "tools", dirs_exist_ok=True)
    manifest["original_pause_started"] = True
    manifest["restored"] = False
    verify_original_inventory(manifest["original"])
    write_json(folder / "manifest.json", manifest)
    before = fingerprint()
    outcome = {"status": "running", "source_before": before, "project": manifest["project"]}
    report_path = (
        folder / ("targeted-report-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json")
        if diagnostic or browser_only
        else folder / "report.json"
    )
    if report_path.exists():
        history = folder / "history"
        history.mkdir(exist_ok=True)
        shutil.copyfile(
            report_path,
            history / ("report-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json"),
        )
    write_json(report_path, outcome)
    try:
        command(
            ["docker", "stop", *[x["id"] for x in manifest["original"]]],
            log=folder / "pause-original.log",
            timeout=180,
        )
        print(json.dumps({"stage": "isolated-start", "project": manifest["project"]}), flush=True)
        compose(
            folder,
            "up",
            "-d",
            "--pull",
            "never",
            "postgres",
            "postgres-checkpoint",
            "postgres-auth",
            "keycloak",
            "etcd",
            "object-storage",
            "milvus",
            "stub",
            "gateway",
        )
        wait_http(f"http://127.0.0.1:{manifest['ports']['stub']}/health")
        wait_http(
            f"http://127.0.0.1:{manifest['ports']['auth']}/realms/{manifest['project']}/.well-known/openid-configuration"
        )
        compose(folder, "run", "--rm", "--no-deps", "migration", timeout=180)
        compose(folder, "run", "--rm", "--no-deps", "api", "python", "/acceptance/provision.py")
        compose(
            folder,
            "up",
            "-d",
            "--no-deps",
            "api",
            "extraction-worker",
            "invoice-segmentation-worker",
        )
        wait_http(f"http://127.0.0.1:{manifest['ports']['api']}/api/v1/health")
        if diagnostic:
            refs = json.loads((folder / "evidence/references.json").read_text(encoding="utf-8"))
            identity = refs.get("publication-paired")
            if identity:
                print(
                    compose(
                        folder,
                        "exec",
                        "-T",
                        "api",
                        "python",
                        "/acceptance/probe.py",
                        "sources",
                        "--index",
                        "cases-publication-" + identity[:32],
                    ),
                    flush=True,
                )
            return
        if browser_only:
            command(
                ["node", "scripts/build-branch-preview.mjs", folder],
                log=folder / "browser-targeted-build.log",
            )
            command(
                [
                    ROOT / "artifacts/ui-venv/Scripts/python.exe",
                    ROOT / "frontend/tests/branch.browser.py",
                    "--folder",
                    folder,
                    "--quick",
                ],
                log=folder / "browser-targeted.log",
                timeout=120,
            )
            outcome["status"] = "targeted_complete"
            return
        from .scenarios import run

        run(folder)
        outcome["status"] = "passed"
    except BaseException as error:
        outcome.update(status="failed", error_type=type(error).__name__)
        raise
    finally:
        try:
            restore(folder)
            outcome["original_restored"] = True
        finally:
            outcome["source_after"] = fingerprint()
            outcome["source_changed"] = outcome["source_before"] != outcome["source_after"]
            scenario = (
                json.loads((folder / "scenario-report.json").read_text(encoding="utf-8"))
                if (folder / "scenario-report.json").exists()
                else {}
            )
            outcome["scenario_passed"] = scenario.get("passed", False)
            outcome["passed"] = (
                outcome["status"] == "passed"
                and outcome.get("original_restored") is True
                and not outcome["source_changed"]
                and outcome["scenario_passed"]
            )
            outcome["business_acceptance_passed"] = False
            outcome["production_acceptance_passed"] = False
            write_json(report_path, outcome)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--restore", action="store_true")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--browser-only", action="store_true")
    args = parser.parse_args()
    if args.restore and args.folder is None:
        parser.error("--restore requires --folder")
    from .protection import exclusive_run, pid_alive

    lock = OUTPUT / "active.lock"
    if args.restore:
        if lock.exists():
            prior = json.loads(lock.read_text(encoding="utf-8"))
            if pid_alive(prior["pid"]):
                raise RuntimeError("AcceptanceControllerAlreadyRunning")
            if Path(prior["folder"]).resolve() != args.folder.resolve():
                raise RuntimeError("RestoreOwnerFolderMismatch")
        folder = validate_folder(args.folder, OUTPUT)
        restore(folder)
        if lock.exists():
            lock.unlink()
        return
    with exclusive_run(lock, args.folder or OUTPUT) as ownership:
        try:
            _main_execution(args)
        except BaseException:
            chosen = getattr(args, "resolved_folder", args.folder)
            if chosen is not None and (Path(chosen) / "manifest.json").exists():
                retained = json.loads((Path(chosen) / "manifest.json").read_text(encoding="utf-8"))
                ownership["retain"] = retained.get("original_pause_started") and not retained.get(
                    "restored"
                )
            raise


def _main_execution(args):
    folder = validate_folder(args.folder, OUTPUT) if args.folder else prepare()
    args.resolved_folder = folder
    lock = OUTPUT / "active.lock"
    if lock.exists():
        import os

        claim = json.loads(lock.read_text(encoding="utf-8"))
        if claim["pid"] != os.getpid():
            raise RuntimeError("ControllerLockOwnershipChanged")
        claim["folder"] = str(folder)
        write_json(lock, claim)
    print(json.dumps({"artifact_folder": str(folder)}), flush=True)
    if not args.prepare_only:
        execute(folder, diagnostic=args.diagnose, browser_only=args.browser_only)


if __name__ == "__main__":
    main()
