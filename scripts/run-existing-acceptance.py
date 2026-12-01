"""有限验收当前开发栈；不创建容器、部署代码、写业务或请求模型。"""

import argparse
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from branch_acceptance.controller import (
    baseline,
    baseline_matches,
    fingerprint,
    original_inventory,
)

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "artifacts/existing-stack-acceptance"


def inventory_matches(before, after):
    """仅比较容器身份与镜像；顺序和可变标签不作为运行版本证明。"""
    return {(row["id"], row["image"]) for row in before} == {
        (row["id"], row["image"]) for row in after
    }


def accepted(report):
    return (
        report.get("browser_passed") is True
        and report.get("business_unchanged") is True
        and report.get("runtime_unchanged") is True
        and report.get("source_changed") is False
        and not report.get("error_type")
    )


def execute(folder):
    folder.mkdir(parents=True, exist_ok=False)
    report = {
        "kind": "existing-stack-readonly",
        "status": "running",
        "source_before": fingerprint(),
        "passed": False,
        "global_acceptance_passed": False,
        "business_acceptance_passed": False,
        "production_acceptance_passed": False,
        "side_effects": {"business_writes": 0, "model_requests": 0, "containers_created": 0},
    }
    before, inventory = None, None
    try:
        # 必须先读保护基线；停止标志或队列检查失败时不启动浏览器。
        before, inventory = baseline(), original_inventory()
        write(folder / "before.json", before)
        write(folder / "runtime-before.json", inventory)
        with (folder / "browser.log").open("w", encoding="utf-8") as output:
            result = subprocess.run(
                [
                    str(ROOT / "artifacts/ui-venv/Scripts/python.exe"),
                    str(ROOT / "scripts/acceptance-live-browser.py"),
                    "--output",
                    str(folder / "browser"),
                    "--matrix",
                ],
                cwd=ROOT,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=600,
                check=False,
            )
        browser = json.loads((folder / "browser/report.json").read_text(encoding="utf-8"))
        report["browser_passed"] = result.returncode == 0 and browser["passed"] is True
        report["browser_matrix_count"] = len(browser.get("matrix", []))
        report["roles"] = browser.get("roles", [])
        report["blocked_write_count"] = len(browser.get("blocked_writes", []))
    except Exception as error:
        # 不保存原始异常正文，避免凭据、业务值或远程响应进入报告。
        report["error_type"] = type(error).__name__
    finally:
        try:
            if before is not None and inventory is not None:
                after, runtime = baseline(), original_inventory()
                write(folder / "after.json", after)
                write(folder / "runtime-after.json", runtime)
                report["business_unchanged"] = baseline_matches(before, after)
                report["runtime_unchanged"] = inventory_matches(inventory, runtime)
        except Exception as error:
            report["protection_error_type"] = type(error).__name__
        report["source_after"] = fingerprint()
        report["source_changed"] = report["source_before"] != report["source_after"]
        report["passed"] = accepted(report)
        report["status"] = "passed" if report["passed"] else "failed"
        write(folder / "report.json", report)
    return report


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    folder = (args.output or OUTPUT / datetime.now(UTC).strftime("%Y%m%d-%H%M%S")).resolve()
    if not folder.is_relative_to((ROOT / "artifacts").resolve()):
        parser.error("输出必须位于项目 artifacts 下")
    report = execute(folder)
    print(json.dumps({"folder": str(folder), "passed": report["passed"]}, ensure_ascii=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
