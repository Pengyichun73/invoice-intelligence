"""按固定发布身份执行单一步骤；未知结果不自动重发。"""

import argparse
import importlib.util
import json
import math
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]


def request_timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or not 30 <= seconds <= 7200:
        raise argparse.ArgumentTypeError("Request timeout must be between 30 and 7200 seconds")
    return seconds


def summarize(data: dict) -> dict:
    result = {key: data.get(key) for key in (
        "publication_id", "status", "reason_code", "case_projection_counts",
        "cumulative_budget", "new_request_required",
    )}
    result["stages"] = {}
    for name, value in data.get("stages", {}).items():
        if not isinstance(value, dict):
            continue
        result["stages"][name] = {key: value[key] for key in (
            "catalog_version", "index_version", "run_id", "preview_reference",
            "acceptance_reference", "status", "targets", "checks", "gold",
        ) if key in value}
        report = value.get("source_report")
        if isinstance(report, dict):
            result["stages"][name]["source_report"] = {
                key: report.get(key) for key in ("eligible_count", "excluded_count", "reference")
            }
    for name in ("validation", "memory_validation"):
        value = data.get(name)
        if isinstance(value, dict):
            result[name] = {key: value.get(key) for key in (
                "status", "run_id", "run_status", "failure_code", "preview_reference",
                "acceptance_reference", "checks", "targets", "gold", "trace_id",
                "provider_failure_code", "legacy_failure_code",
            )}
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("publication_id")
    parser.add_argument("action", choices=(
        "status", "project", "validation-preview", "cost-confirmation", "issue",
        "prepare-cases", "project-cases", "activate", "recover", "validation-recovery-preview",
    ))
    parser.add_argument("--kind", choices=("catalog", "memory"), default="catalog")
    parser.add_argument("--gold")
    parser.add_argument("--targets", nargs="+")
    parser.add_argument("--authorized-cost", action="store_true")
    parser.add_argument("--resubmit", action="store_true")
    parser.add_argument("--fresh-execution", action="store_true")
    parser.add_argument("--additional-attempts", type=int, choices=range(4), default=0)
    parser.add_argument("--reason", default="")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=request_timeout, default=3600.0)
    args = parser.parse_args()
    if args.fresh_execution and (not args.resubmit or args.action != "cost-confirmation"):
        parser.error("--fresh-execution requires cost-confirmation --resubmit")
    if args.report.exists():
        print(args.report.read_text(encoding="utf-8"))
        return 0
    state = {"publication_id": args.publication_id, "action": args.action,
             "timeout_seconds": args.timeout_seconds,
             "kind": args.kind, "status": "reserved"}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with args.report.open("x", encoding="utf-8") as stream:
        json.dump(state, stream)
    try:
        spec = importlib.util.spec_from_file_location(
            "acceptance_auth", ROOT / "scripts/verify-acceptance-auth.py",
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("Authentication helper unavailable")
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        token = helper.token_for("admin", (
            ROOT / "secrets/acceptance_admin_password.txt"
        ).read_text(encoding="utf-8").strip())
        path = "/api/v1/field-semantics/catalog-publications/" + args.publication_id
        with httpx.Client(base_url="http://127.0.0.1:8200", timeout=args.timeout_seconds,
                          trust_env=False, headers={"Authorization": "Bearer " + token}) as client:
            response = client.get(path)
            response.raise_for_status()
            before = response.json()
            state["before"] = summarize(before)
            if args.action == "status":
                state.update(status="read_completed", result=summarize(before))
                return 0
            if before.get("new_request_required"):
                raise RuntimeError("Publication runtime changed")
            payload = None
            if args.action == "validation-recovery-preview":
                name = "validation" if args.kind == "catalog" else "memory_validation"
                current = before.get(name) or {}
                if current.get("status") != "failed" or not current.get("run_id"):
                    raise ValueError("Persisted failed validation required")
                payload = {"kind": args.kind, "previous_run_id": current["run_id"],
                           "preview_reference": current["preview_reference"]}
                if args.additional_attempts:
                    if not args.reason.strip():
                        raise ValueError("Explicit retry authorization reason required")
                    payload.update(additional_attempts=args.additional_attempts, reason=args.reason)
            elif args.action == "validation-preview":
                if not args.gold or not args.targets:
                    raise ValueError("Frozen Gold and explicit targets required")
                payload = {"kind": args.kind, "gold_document_id": args.gold,
                           "targets": args.targets}
            elif args.action == "cost-confirmation":
                if not args.authorized_cost:
                    raise ValueError("Explicit cost authorization required")
                stage = "validation" if args.kind == "catalog" else "memory_validation"
                preview = before.get("stages", {}).get(stage) or {}
                payload = {"kind": args.kind, "preview_reference": preview["preview_reference"],
                           "reason": "用户明确授权本次新发布两阶段模型验收，共享最多24次发送预算"}
                if args.resubmit:
                    payload["resubmission_id"] = uuid4().hex
                    payload["reason"] = args.reason.strip() or "用户明确授权不限人工尝试次数，直接重提固定发布的文本验收"
                    state["resubmission_id"] = payload["resubmission_id"]
                    if args.fresh_execution:
                        payload["fresh_execution"] = True
                        payload["reason"] = args.reason.strip() or "用户授权独立视觉及文本自动重验，不复用人工更正或旧视觉结果"
                        state["fresh_execution"] = True
            elif args.action == "issue":
                payload = {"kind": args.kind}
            state["status"] = "request_reserved"
            args.report.write_text(json.dumps(state, ensure_ascii=True, indent=2), encoding="utf-8")
            response = client.post(path + "/" + args.action, json=payload)
            state["http_status"] = response.status_code
            state["trace_id"] = response.headers.get("x-trace-id")
            response.raise_for_status()
            state.update(status="request_completed", result=summarize(response.json()))
            return 0
    except Exception as error:
        state.update(status="failed_or_unknown", error_type=type(error).__name__)
        if isinstance(error, httpx.HTTPStatusError):
            state["http_status"] = error.response.status_code
        return 1
    finally:
        args.report.write_text(json.dumps(state, ensure_ascii=True, indent=2), encoding="utf-8")
        print(json.dumps(state, ensure_ascii=True))


if __name__ == "__main__":
    raise SystemExit(main())
