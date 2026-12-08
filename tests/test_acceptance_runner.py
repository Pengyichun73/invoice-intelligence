"""验收执行器必须保留失败、超时和执行期间源码变化。"""

import importlib.util
import json
import os
import sys
from argparse import Namespace
from pathlib import Path

import pytest


@pytest.fixture
def runner():
    path = Path(__file__).resolve().parents[1] / "scripts/run-acceptance.py"
    spec = importlib.util.spec_from_file_location("acceptance_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_source_fingerprint_includes_ignored_test_sources(runner, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **kw: type(
        "GitFiles", (), {"stdout": b""},
    )())
    tests = tmp_path / "tests"
    tests.mkdir()
    source = tests / "test_synthetic.py"
    source.write_text("before", encoding="utf-8")
    before = runner.fingerprint()
    source.write_text("after", encoding="utf-8")
    assert runner.fingerprint() != before


@pytest.mark.parametrize("exit_code", [0, 7])
def test_executor_reports_real_exit_and_keeps_log(runner, tmp_path, exit_code):
    result = runner.execute(
        "synthetic",
        [sys.executable, "-c", f"print('synthetic');raise SystemExit({exit_code})"],
        tmp_path,
        tmp_path,
        os.environ.copy(),
    )
    assert result["exit_code"] == exit_code
    assert result["status"] == ("passed" if exit_code == 0 else "failed")
    assert "synthetic" in (tmp_path / result["log"]).read_text(encoding="utf-8")


def test_executor_timeout_is_not_a_pass(runner, tmp_path):
    result = runner.execute(
        "timeout",
        [sys.executable, "-c", "import time;time.sleep(1)"],
        tmp_path,
        tmp_path,
        os.environ.copy(),
        timeout=0.1,
    )
    assert result["status"] == "timeout"
    assert result["exit_code"] is None


def test_stop_request_does_not_execute_tests(runner, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "OUTPUT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run-acceptance.py", "--stop-watch"])
    monkeypatch.setattr(runner, "fingerprint", lambda: pytest.fail("must not run a round"))
    assert runner.main() == 0
    assert (tmp_path / "watch-stop").read_text(encoding="utf-8") == "stop"


def test_round_retains_failed_build_and_requires_rerun_when_source_changes(
    runner,
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(runner, "OUTPUT", tmp_path)
    fingerprints = iter(("before", "after"))
    monkeypatch.setattr(runner, "fingerprint", lambda: next(fingerprints))
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **kw: "synthetic-commit")

    def execute(name, *args, **kwargs):
        return {"task": name, "status": "failed" if name == "isolated-build" else "passed"}

    monkeypatch.setattr(runner, "execute", execute)
    report, watched = runner.run_round(Namespace(profile="core", live=False))
    assert report["source_changed"]
    assert not report["passed"]
    assert not report["business_acceptance_passed"]
    assert watched == "before"
    assert any(item["status"] == "blocked" for item in report["results"])
    assert {gate["id"] for gate in report["human_gates"]} == {"B01", "B03", "P01-P08"}


def test_lint_summary_retains_rules_locations_and_counts(runner, tmp_path):
    diagnostics = [
        {
            "code": "E501",
            "filename": str(runner.ROOT / "tests/synthetic.py"),
            "location": {"row": 4, "column": 101},
            "message": "Line too long",
        },
        {
            "code": "I001",
            "filename": str(runner.ROOT / "tests/synthetic.py"),
            "location": {"row": 1, "column": 1},
            "message": "Import order",
        },
    ]
    (tmp_path / "lint.log").write_text(json.dumps(diagnostics), encoding="utf-8")
    summary = runner.lint_summary(tmp_path)
    assert summary["available"]
    assert summary["total"] == 2
    assert summary["by_rule"] == {"E501": 1, "I001": 1}
    assert summary["by_file"]["tests/synthetic.py"] == 2
    saved = json.loads((tmp_path / summary["report"]).read_text(encoding="utf-8"))
    assert saved["items"][0]["line"] == 4


def test_invalid_lint_output_cannot_be_reported_as_clean(runner, tmp_path):
    (tmp_path / "lint.log").write_text("synthetic tool failure", encoding="utf-8")
    summary = runner.lint_summary(tmp_path)
    assert not summary["available"]
    assert summary["total"] is None


def test_branch_report_requires_stable_source_and_restored_original(runner, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    folder = tmp_path / "artifacts/branch-acceptance/run"
    folder.mkdir(parents=True)
    path = folder / "report.json"
    content = {
        "passed": True,
        "original_restored": True,
        "scenario_passed": True,
        "source_changed": False,
        "source_before": "source",
        "source_after": "source",
    }
    path.write_text(json.dumps(content), encoding="utf-8")
    assert runner.branch_result(path, "source")["passed"]
    assert not runner.branch_result(path, "changed")["passed"]
    for field in ("original_restored", "scenario_passed"):
        path.write_text(json.dumps({**content, field: False}), encoding="utf-8")
        assert not runner.branch_result(path, "source")["passed"]
    assert not runner.branch_result(None, "source")["passed"]


@pytest.mark.parametrize(
    "failed",
    [
        None,
        "correctness-lint",
        "changed-style-lint",
        "frontend",
        "workspace-browser",
        "governance-browser",
        "source",
    ],
)
def test_regression_gate_never_hides_required_failures(runner, tmp_path, monkeypatch, failed):
    monkeypatch.setattr(runner, "OUTPUT", tmp_path)
    fingerprints = iter(("before", "after" if failed == "source" else "before"))
    monkeypatch.setattr(runner, "fingerprint", lambda: next(fingerprints))
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **kw: "synthetic-commit")

    def execute(name, command, cwd, output, env, **kwargs):
        if name == "lint":
            (output / "lint.log").write_text("[]", encoding="utf-8")
        return {"task": name, "status": "failed" if name in {"lint", failed} else "passed"}

    monkeypatch.setattr(runner, "execute", execute)
    report, _ = runner.run_round(Namespace(profile="core", live=False))
    assert report["regression_passed"] is (failed is None)
    assert report["correctness_lint_passed"] is (failed != "correctness-lint")
    assert not report["lint_clean"]
    assert not report["passed"]
    assert not report["business_acceptance_passed"]


@pytest.mark.parametrize("profile", ["core", "full"])
@pytest.mark.parametrize("lint_clean", [False, True])
def test_global_gate_requires_full_regression(runner, tmp_path, monkeypatch, profile, lint_clean):
    monkeypatch.setattr(runner, "OUTPUT", tmp_path)
    monkeypatch.setattr(runner, "fingerprint", lambda: "stable")
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *a, **kw: "synthetic")
    monkeypatch.setattr(runner, "branch_result", lambda *args: {"passed": True})

    def execute(name, command, cwd, output, env, **kwargs):
        if name == "lint":
            (output / "lint.log").write_text(
                "[]"
                if lint_clean
                else json.dumps(
                    [
                        {
                            "code": "E501",
                            "filename": "synthetic",
                            "location": {"row": 1, "column": 101},
                            "message": "synthetic",
                        }
                    ]
                ),
                encoding="utf-8",
            )
        return {"task": name, "status": "failed" if name == "lint" and not lint_clean else "passed"}

    monkeypatch.setattr(runner, "execute", execute)
    report, _ = runner.run_round(Namespace(profile=profile, live=False))
    assert report["regression_passed"]
    assert report["global_acceptance_passed"] is (profile == "full" and lint_clean)
