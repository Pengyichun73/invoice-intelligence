"""执行一轮验收，或监听源码变化后重新验收；不执行真实治理和模型请求。"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "artifacts/continuous-acceptance"
PYTHON = ROOT / ".venv/Scripts/python.exe"
BROWSER_PYTHON = ROOT / "artifacts/ui-venv/Scripts/python.exe"
CORE = [
    "test_candidate_query_api.py",
    "test_auth_security.py",
    "test_review_task_service.py",
    "test_memory_gold.py",
    "test_memory_gold_repository.py",
    "test_field_alias_lifecycle.py",
    "test_accuracy_publication.py",
    "test_current_evidence_review.py",
    "test_local_codex_responses.py",
    "test_memory_index_summary.py",
    "test_pattern_source_freshness.py",
    "test_promotion_trusted_evidence.py",
    "test_transaction_analysis.py",
    "test_paired_index_publication.py",
    "test_acceptance_runner.py",
    "test_publication_evidence_retention.py",
    "test_harness_worker_postmortem.py",
    "test_local_codex_retry_policy.py",
    "test_invoice_acceptance.py",
    "test_null_semantics.py",
    "test_governance_release.py",
    "test_governance_recovery.py",
    "test_catalog_publication_coordinator.py",
    "test_catalog_publication_api.py",
    "test_binding_score_summary.py",
    "test_binding_full_chain.py",
    "test_knowledge_abc.py",
    "test_governance_page_reads.py",
    "test_branch_acceptance_safety.py",
    "test_parent_child_transactions.py",
    "test_training_precondition_errors.py",
    "test_harness_budget_fairness.py",
    "test_harness_snapshot_reuse.py",
    "test_harness_postmortem_scope.py",
    "test_existing_acceptance.py",
    "test_shared_acceptance.py",
    "test_shared_dependency_preflight.py",
    "test_reference_fact_adapter.py",
    "test_hybrid_postgres_transport.py",
    "test_extraction_fencing.py",
    "test_optimization_operations.py",
    "test_optimization_rerank.py",
    "test_ocr_visual_priority.py",
]


def style_files():
    files = json.loads((ROOT / "scripts/acceptance-style-scope.json").read_text(encoding="utf-8"))
    if not isinstance(files, list) or not files or len(set(files)) != len(files):
        raise ValueError("Invalid acceptance style scope")
    for name in files:
        path = (ROOT / name).resolve()
        if not path.is_relative_to(ROOT) or path.suffix != ".py" or not path.is_file():
            raise ValueError("Acceptance style scope must contain existing workspace Python files")
    return files


def lint_summary(folder):
    try:
        diagnostics = json.loads((folder / "lint.log").read_text(encoding="utf-8"))
        if not isinstance(diagnostics, list):
            raise ValueError("Invalid lint diagnostics")
        items = [
            {
                "code": item["code"],
                "file": Path(item["filename"]).relative_to(ROOT).as_posix(),
                "line": item["location"]["row"],
                "column": item["location"]["column"],
                "message": item["message"],
            }
            for item in diagnostics
        ]
        summary = {
            "available": True,
            "total": len(items),
            "by_rule": dict(sorted(Counter(item["code"] for item in items).items())),
            "by_file": dict(sorted(Counter(item["file"] for item in items).items())),
        }
    except (OSError, ValueError, KeyError, TypeError):
        items = []
        summary = {"available": False, "total": None, "by_rule": {}, "by_file": {}}
    summary["report"] = "lint-remaining.json"
    (folder / summary["report"]).write_text(
        json.dumps({**summary, "items": items}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def fingerprint():
    result = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            "src",
            "tests",
            "migrations",
            "frontend/src",
            "frontend/tests",
            "scripts",
            "pyproject.toml",
            "frontend/package.json",
            "frontend/package-lock.json",
            "frontend/vite.config.js",
        ],
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    digest = hashlib.sha256()
    names = set(result.stdout.decode("utf-8").split("\0")) - {""}
    # 测试目录沿用历史忽略规则，仍须将实际执行的测试源码纳入本轮指纹。
    names.update(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").rglob("*.py"))
    names.update(path.relative_to(ROOT).as_posix()
                 for path in (ROOT / "frontend/tests").rglob("*")
                 if path.is_file() and path.suffix in {".js", ".cjs", ".py"})
    for name in sorted(names):
        path = ROOT / name
        digest.update(name.encode("utf-8"))
        digest.update(path.read_bytes() if path.is_file() else b"<deleted>")
    return digest.hexdigest()


def branch_result(path, expected_source):
    if path is None:
        return {"status": "not_executed", "passed": False}
    target = Path(path).resolve()
    if not target.is_relative_to((ROOT / "artifacts/branch-acceptance").resolve()):
        return {"status": "invalid_location", "passed": False}
    try:
        content = json.loads(target.read_text(encoding="utf-8"))
        passed = (
            content.get("passed") is True
            and content.get("original_restored") is True
            and content.get("scenario_passed") is True
            and content.get("source_changed") is False
            and content.get("source_before") == expected_source == content.get("source_after")
        )
        return {
            "status": "passed" if passed else "failed_or_stale",
            "passed": passed,
            "report": target.relative_to(ROOT).as_posix(),
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return {"status": "invalid_report", "passed": False}


def execute(name, command, cwd, output, env, timeout=900):
    started = time.monotonic()
    code = None
    with (output / f"{name}.log").open("w", encoding="utf-8") as log:
        try:
            result = subprocess.run(
                [str(item) for item in command],
                cwd=cwd,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
            code = result.returncode
            status = "passed" if code == 0 else "failed"
        except subprocess.TimeoutExpired:
            status = "timeout"
        except OSError as error:
            status = "unavailable"
            log.write(type(error).__name__)
    result = {
        "task": name,
        "status": status,
        "exit_code": code,
        "seconds": round(time.monotonic() - started, 2),
        "log": f"{name}.log",
    }
    if name == "backend" and (output / "backend.xml").is_file():
        cases = list(ElementTree.parse(output / "backend.xml").iter("testcase"))
        result["counts"] = {
            "tests": len(cases),
            "failures": sum(c.find("failure") is not None for c in cases),
            "errors": sum(c.find("error") is not None for c in cases),
            "skipped": sum(c.find("skipped") is not None for c in cases),
        }
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return result


def run_round(args):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone(timedelta(hours=8)))
    folder = OUTPUT / now.strftime("%Y%m%d-%H%M%S-%f")
    folder.mkdir()
    before = fingerprint()
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "FRONTEND_TEST_DIST": str(folder / "dist"),
        "PLAYWRIGHT_MODULE": str(
            ROOT / "artifacts/ui-venv/Lib/site-packages/playwright/driver/package"
        ),
        "BROWSER_EXECUTABLE": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    }
    backend = [PYTHON, "-m", "pytest", "-q", "--tb=short", f"--junitxml={folder / 'backend.xml'}"]
    if args.profile == "core":
        backend.extend(str(ROOT / "tests" / name) for name in CORE)
    jobs = [
        ("backend", backend, ROOT),
        (
            "frontend",
            ["node", "--test", *sorted((ROOT / "frontend/tests").glob("*.test.js"))],
            ROOT / "frontend",
        ),
        (
            "lint",
            [
                PYTHON,
                "-m",
                "ruff",
                "check",
                "src",
                "tests",
                "scripts/run-acceptance.py",
                "scripts/acceptance-live-browser.py",
                "--output-format",
                "json",
            ],
            ROOT,
        ),
        (
            "correctness-lint",
            [
                PYTHON,
                "-m",
                "ruff",
                "check",
                "src",
                "tests",
                "scripts/run-acceptance.py",
                "scripts/acceptance-live-browser.py",
                "--select",
                "F",
                "--output-format",
                "concise",
            ],
            ROOT,
        ),
        (
            "changed-style-lint",
            [
                PYTHON,
                "-m",
                "ruff",
                "check",
                "--select",
                "E,I",
                *style_files(),
                "--output-format",
                "concise",
            ],
            ROOT,
        ),
        (
            "production-build",
            ["node", ROOT / "frontend/node_modules/vite/bin/vite.js", "build"],
            ROOT / "frontend",
        ),
        ("isolated-build", ["node", ROOT / "scripts/build-acceptance-preview.mjs"], ROOT),
    ]
    results = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(execute, name, command, cwd, folder, env) for name, command, cwd in jobs
        ]
        results.extend(future.result() for future in futures)
    if next(item for item in results if item["task"] == "isolated-build")["status"] == "passed":
        for name, command in [
            ("workspace-browser", [BROWSER_PYTHON, ROOT / "frontend/tests/workspace.browser.py"]),
            ("console-browser", ["node", ROOT / "frontend/tests/console.browser.cjs"]),
            ("interaction-browser", ["node", ROOT / "frontend/tests/uiUx.browser.cjs"]),
            ("governance-browser", [BROWSER_PYTHON, ROOT / "frontend/tests/governance.browser.py"]),
            ("optimization-browser", [BROWSER_PYTHON,
                                      ROOT / "frontend/tests/optimization.browser.py"]),
        ]:
            if name == "workspace-browser" and args.profile == "core":
                command.append("--quick")
            env["FRONTEND_TEST_OUTPUT"] = str(folder / name)
            results.append(execute(name, command, ROOT, folder, env))
    else:
        results.append(
            {"task": "isolated-browsers", "status": "blocked", "reason": "isolated-build"}
        )
    if args.live:
        results.append(
            execute(
                "live-browser",
                [
                    BROWSER_PYTHON,
                    ROOT / "scripts/acceptance-live-browser.py",
                    "--output",
                    folder / "live-browser",
                ],
                ROOT,
                folder,
                env,
                timeout=300,
            )
        )
    after = fingerprint()
    by_task = {item["task"]: item for item in results}
    remaining_lint = lint_summary(folder)
    required = {
        "backend",
        "frontend",
        "production-build",
        "isolated-build",
        "workspace-browser",
        "console-browser",
        "interaction-browser",
        "governance-browser",
        "optimization-browser",
        "correctness-lint",
        "changed-style-lint",
    }
    if args.live:
        required.add("live-browser")
    regression_passed = before == after and all(
        by_task.get(name, {}).get("status") == "passed" for name in required
    )
    branches = branch_result(getattr(args, "branch_report", None), after)
    lint_clean = (
        by_task["lint"]["status"] == "passed"
        and remaining_lint["available"]
        and remaining_lint["total"] == 0
    )
    report = {
        "started_at": now.isoformat(),
        "profile": args.profile,
        "source_before": before,
        "source_after": after,
        "source_changed": before != after,
        "base_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "results": results,
        "human_gates": [
            {"id": "B01", "status": "awaiting_input", "need": "获准原件、独立参考值及分歧裁决依据"},
            {
                "id": "B03",
                "status": "awaiting_input",
                "need": "真实样本审核、准入、别名和 Gold 决定由授权人员确认",
            },
            {"id": "P01-P08", "status": "not_executed", "need": "生产与独立中间件验收单独推进"},
        ],
        "regression_passed": regression_passed,
        "isolated_branches": branches,
        "global_acceptance_passed": args.profile == "full"
        and regression_passed
        and lint_clean
        and branches["passed"],
        "correctness_lint_passed": by_task["correctness-lint"]["status"] == "passed",
        "lint_clean": lint_clean,
        "remaining_lint": remaining_lint,
        "passed": before == after
        and lint_clean
        and (branches["passed"] if getattr(args, "branch_report", None) else True)
        and all(item["status"] == "passed" for item in results),
    }
    report["business_acceptance_passed"] = False
    content = json.dumps(report, ensure_ascii=False, indent=2)
    (folder / "report.json").write_text(content, encoding="utf-8")
    (OUTPUT / "latest.json").write_text(content, encoding="utf-8")
    print(
        json.dumps(
            {
                "report": str(folder / "report.json"),
                "passed": report["passed"],
                "regression_passed": regression_passed,
                "lint_clean": lint_clean,
                "source_changed": report["source_changed"],
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return report, before if before != after else after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("core", "full"), default="full")
    parser.add_argument("--live", action="store_true", help="独立测试账号登录及真实业务只读检查")
    parser.add_argument(
        "--branch-report", type=Path, help="合并同一源码版本的独立贯通报告，不自动停启服务"
    )
    parser.add_argument("--watch", action="store_true", help="仅源码变化时重新执行，不定时重复治理")
    parser.add_argument(
        "--skip-initial", action="store_true", help="监听启动时不重复执行已完成的一轮"
    )
    parser.add_argument("--interval", type=int, default=15)
    parser.add_argument("--stop-watch", action="store_true", help="请求监听器在本轮结束后停止")
    args = parser.parse_args()
    if args.stop_watch:
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / "watch-stop").write_text("stop", encoding="utf-8")
        print("已请求停止监听；正在执行的一轮会先保存结果。", flush=True)
        return 0
    if args.interval < 5 or (args.skip_initial and not args.watch):
        parser.error("interval must be >=5; skip-initial requires watch")
    report = None
    previous = fingerprint()
    if not args.skip_initial:
        report, previous = run_round(args)
    if args.watch:
        OUTPUT.mkdir(parents=True, exist_ok=True)
        state = {
            "pid": os.getpid(),
            "profile": args.profile,
            "live": args.live,
            "interval": args.interval,
        }
        state_path = OUTPUT / "watch.json"
        stop_path = OUTPUT / "watch-stop"
        stop_path.unlink(missing_ok=True)
        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        try:
            while True:
                time.sleep(args.interval)
                if stop_path.exists():
                    break
                current = fingerprint()
                if current != previous:
                    _, previous = run_round(args)
        except KeyboardInterrupt:
            return 0
        finally:
            state["stopped"] = True
            state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return 0 if report is None or report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
