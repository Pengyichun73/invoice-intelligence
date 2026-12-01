"""53 张原件验收：参考只在内存解析，状态只保留引用和判定，禁止自动重提。"""

import argparse
import hashlib
import hmac
import json
import os
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from invoice_acceptance_client import CREDENTIALS, ROOT, AcceptanceClient
from invoice_acceptance_core import (
    FIELDS,
    SCORING_POLICY_VERSION,
    blocked_submission,
    can_recheck_preflight,
    can_reconcile_read,
    choose_pilot,
    merge_references,
    reference_summary,
    score_fields,
)
from PIL import Image

BASE = ROOT / ".data/invoice-acceptance"
# 仅此已获用户确认的文件可作为本轮本地人工依据；新文件不自动获得信任。
APPROVED_LOCAL_REFERENCES = {
    "字段真值.json": "460defb5f5237a3643e5f6c59ac6dc8f62133e60396063f9ffdab03bebf425e2",
}


@contextmanager
def session_lock(folder):
    """操作系统持锁，进程退出自动释放；禁止并发修改同一验收清单。"""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "writer.lock").open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("AcceptanceAlreadyRunning") from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def server_elapsed_seconds(run):
    """服务端生命周期包含排队和中断，不等同于模型执行时间。"""
    try:
        start = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
        elapsed = (end - start).total_seconds()
    except (KeyError, TypeError, ValueError):
        return None
    return round(elapsed, 2) if elapsed >= 0 else None


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def save(path, data):
    temporary = path.with_suffix(".pending")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def sources_for(root, cases, inventory):
    grouped = {case["checksum"]: [] for case in cases}
    for source in inventory["sources"]:
        if source["checksum"] in grouped:
            grouped[source["checksum"]].append(source)
    for case in cases:
        if case.get("ai_null_hints"):
            grouped[case["checksum"]].append(
                {
                    "id": f"ai-original-image:{case['checksum']}",
                    "kind": "ai",
                    "fields": {
                        name: {"state": "absent", "value": None} for name in case["ai_null_hints"]
                    },
                }
            )
    for relative, expected_checksum in APPROVED_LOCAL_REFERENCES.items():
        path = (root / relative).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError("ApprovedLocalReferenceUnavailable")
        if checksum(path) != expected_checksum:
            raise ValueError("ApprovedLocalReferenceChanged")
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, list):
            continue
        for row in payload:
            if not isinstance(row, dict) or not isinstance(row.get("fields"), dict):
                continue
            matches = [c for c in cases if Path(c["source"]).name == Path(row.get("file", "")).name]
            if not matches:
                continue
            if len(matches) != 1:
                raise ValueError("Local reference image matching must be unique")
            case = matches[0]
            grouped[case["checksum"]].append(
                {
                    "id": f"local:{checksum(path)}:{case['id']}",
                    "kind": "local_human",
                    "schema_version": "legacy-19" if "attribute_2" in row["fields"] else "5.0.0",
                    "template_group": row.get("style", ""),
                    "fields": {
                        name: {
                            "state": "present" if value is not None else "unreadable",
                            "value": value,
                        }
                        for name, value in row["fields"].items()
                    },
                }
            )
    return grouped


def references_for(root, cases, client):
    inventory = client.probe("inventory", checksums=[c["checksum"] for c in cases])
    return inventory, sources_for(root, cases, inventory)


def prepare(source, client):
    source = source.resolve(strict=True)
    cases = []
    files = sorted(
        (p for p in source.rglob("*.png") if p.resolve().is_relative_to(source)), key=checksum
    )
    if len(files) != 53 or len({checksum(p) for p in files}) != 53:
        raise ValueError("Expected exactly 53 distinct PNG images")
    for index, path in enumerate(files, 1):
        with Image.open(path) as image:
            cases.append(
                {
                    "id": f"INV-{index:03}",
                    "source": str(path),
                    "checksum": checksum(path),
                    "width": image.width,
                    "height": image.height,
                    "mode": image.mode,
                    "state": "planned",
                    "run_id": None,
                }
            )
    inventory, grouped = references_for(source, cases, client)
    for case in cases:
        sources = grouped[case["checksum"]]
        reference = merge_references(sources)
        case["references"] = reference_summary(reference)
        case["human_fields"] = sum(f["scorable"] for f in reference["fields"].values())
        case["has_gold5"] = any(s["kind"] == "human_gold" for s in sources)
        case["template_group"] = next(
            (s.get("template_group") for s in sources if s.get("template_group")), "unclassified"
        )
        documents = [d for d in inventory["documents"] if d["checksum"] == case["checksum"]]
        case["document_candidates"] = documents
        preferred = {s["id"].split(":")[1] for s in sources if s["kind"] == "human_gold"}
        available = [d for d in documents if d["storage_status"] == "available"]
        available.sort(
            key=lambda d: (d["document_id"] not in preferred, d["created_at"], d["document_id"])
        )
        case["document_id"] = available[0]["document_id"] if available else None
        case["historical_overlap"] = bool(documents)
    pilot = choose_pilot(cases)
    ordered = pilot + [c["id"] for c in cases if c["id"] not in pilot]
    by_id = {c["id"]: c for c in cases}
    cases = [by_id[identity] for identity in ordered]
    for index, case in enumerate(cases):
        case["batch"] = 0 if index < 5 else 1 + (index - 5) // 12
    identity = (
        datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    )
    folder = BASE / identity
    folder.mkdir(parents=True)
    state = {
        "session": identity,
        "source_root": str(source),
        "tenant_id": inventory["tenant_id"],
        "cases": cases,
        "blocked": None,
        "pins": None,
        "execution_budget": 53,
        "reference_policy": "reuse-human-first-ai-separate-v1",
    }
    save(folder / "state.json", state)
    save(BASE / "active.json", {"session": identity})
    report(folder, state)
    return folder, state


def report(folder, state):
    cases = state["cases"]
    scores = [c["judgments"] for c in cases if c.get("judgments")]
    result = {
        "session": state["session"],
        "total_images": len(cases),
        "scope_images": state.get("scope_images", len(cases)),
        "submission_stopped": bool(state.get("submission_stopped")),
        "states": dict(Counter(c["state"] for c in cases)),
        "new_runs": sum(bool(c.get("run_id")) for c in cases),
        "blocked": state["blocked"],
        "reference_fields_available": sum(c["human_fields"] for c in cases),
        "scored_fields": sum(s["scorable_fields"] for s in scores),
        "correct_fields": sum(s["correct_fields"] for s in scores),
        "wrong_auto_passes": sum(s["wrong_auto_passes"] for s in scores),
        "scoring_policy": state.get("scoring_policy"),
        "business_correct_fields": sum(
            s.get("business_correct_fields", s["correct_fields"]) for s in scores
        ),
        "format_difference_fields": sum(s.get("format_difference_fields", 0) for s in scores),
        "semantic_difference_fields": sum(s.get("semantic_difference_fields", 0) for s in scores),
        "business_wrong_auto_passes": sum(
            s.get("business_wrong_auto_passes", s["wrong_auto_passes"]) for s in scores
        ),
        "score_policy_changes": state.get("score_policy_changes", []),
        "reference_disputes": state.get("reference_disputes", []),
        "classification_corrections": state.get("classification_corrections", []),
        "runtime_epochs": state.get("runtime_epochs", []),
        "runtime_restorations": state.get("runtime_restorations", []),
        "accuracy_status": (
            "provisional_pending_reference_disputes"
            if state.get("reference_disputes")
            else "partial_human_reference_only"
        ),
        "server_statuses": dict(
            Counter(c["server_status"] for c in cases if c.get("server_status"))
        ),
        "observed_send_attempts": sum(
            c.get("calls", {}).get("observed_send_attempts", 0) for c in cases
        ),
        "timing_note": (
            "seconds 为本地本次观察耗时；server_elapsed_seconds 为服务端生命周期，含排队和中断"
        ),
        "business_acceptance_passed": False,
        "latest_read_audit": state.get("latest_read_audit"),
        "samples": [
            {
                k: c[k]
                for k in (
                    "id",
                    "batch",
                    "checksum",
                    "state",
                    "run_id",
                    "document_id",
                    "human_fields",
                    "historical_overlap",
                )
            }
            | {
                k: c[k]
                for k in (
                    "judgments",
                    "trace_id",
                    "calls",
                    "seconds",
                    "server_status",
                    "server_elapsed_seconds",
                    "runtime_epoch",
                )
                if k in c
            }
            for c in cases
        ],
    }
    save(folder / "report.json", result)
    return result


def audit_existing(state, client):
    """只读核对已创建 Run，保留原阻断及历史评分，不恢复提交。"""
    if client.probe("pins") != state["pins"]:
        raise RuntimeError("RuntimeChanged")
    observations = []
    for case in state["cases"]:
        if not case.get("run_id"):
            continue
        if checksum(Path(case["source"])) != case["checksum"]:
            raise RuntimeError("OriginalImageChanged")
        _, sources = references_for(Path(state["source_root"]), [case], client)
        reference = merge_references(sources[case["checksum"]])
        if reference_summary(reference) != case["references"]:
            raise RuntimeError("ReferenceSnapshotChanged")
        run, _ = client.request("GET", f"/api/v1/runs/{case['run_id']}")
        details = client.probe("run", run_id=case["run_id"], document_id=case["document_id"])
        observations.append(
            {
                "id": case["id"],
                "run_id": case["run_id"],
                "server_status": run["status"],
                "server_elapsed_seconds": server_elapsed_seconds(run),
                "judgments": score_fields(details["invoice"], reference, details["decisions"]),
                "calls": details["calls"],
            }
        )
    if client.probe("pins") != state["pins"]:
        raise RuntimeError("RuntimeChanged")
    return observations


def apply_format_policy(state, observations):
    """将已授权格式规则应用于新鲜只读快照，保留原评分和阻断历史。"""
    block = state.get("blocked")
    by_id = {item["id"]: item for item in observations}
    if block:
        item = by_id.get(block.get("sample"))
        case = next((c for c in state["cases"] if c["id"] == block.get("sample")), None)
        if (
            block.get("code") != "IncorrectAutomaticAcceptance"
            or not item
            or not case
            or item["run_id"] != case.get("run_id")
            or item["server_status"] not in {"completed", "pending_review"}
            or item["judgments"].get("scoring_policy") != SCORING_POLICY_VERSION
            or item["judgments"].get("business_wrong_auto_passes", 1)
            or not item["judgments"].get("format_difference_fields")
            or item["judgments"].get("unknown_routes", 1)
        ):
            raise ValueError("BlockIsNotAnApprovedFormatDifference")
    for case in state["cases"]:
        item = by_id.get(case["id"])
        if not item:
            continue
        if item["run_id"] != case.get("run_id"):
            raise ValueError("AuditRunChanged")
    state.setdefault("score_policy_changes", []).append(
        {
            "policy": SCORING_POLICY_VERSION,
            "previous_block": block,
            "authorization": "user-confirmed-hyphen-spacing-only",
            "previous_scores": [
                {"id": c["id"], "judgments": c.get("judgments")}
                for c in state["cases"]
                if c.get("run_id")
            ],
        }
    )
    for case in state["cases"]:
        item = by_id.get(case["id"])
        if item:
            case.update(
                {
                    key: item[key]
                    for key in ("judgments", "calls", "server_status", "server_elapsed_seconds")
                    if key in item
                }
            )
            if block and case["id"] == block["sample"]:
                case["state"] = "observed"
    state["scoring_policy"] = SCORING_POLICY_VERSION
    state["latest_read_audit"] = observations
    state["blocked"] = None


def run_batch(folder, state, client, batch, *, only_case=None, observe_only=False):
    path = folder / "state.json"
    if state.get("submission_stopped"):
        return report(folder, state)
    if state["blocked"]:
        return report(folder, state)
    if any(c["batch"] < batch and c["state"] != "observed" for c in state["cases"]):
        raise ValueError("Previous batch must finish before advancing")
    try:
        current_pins = client.probe("preflight" if state["pins"] is None else "pins")
    except Exception as error:
        state["blocked"] = {
            "code": "preflight_failed",
            "error_type": getattr(error, "error_type", type(error).__name__),
        }
        save(path, state)
        return report(folder, state)
    if current_pins["tenant_id"] != state["tenant_id"]:
        raise ValueError("Session tenant does not match authenticated identity")
    if state["pins"] is None:
        state["pins"] = current_pins
    if state["pins"] != current_pins:
        state["blocked"] = {"code": "runtime_changed"}
        save(path, state)
        return report(folder, state)
    for case in (
        c
        for c in state["cases"]
        if c["batch"] == batch and (only_case is None or c["id"] == only_case)
    ):
        if case["state"] == "observed":
            continue
        started = time.monotonic()
        try:
            if observe_only and (not case.get("run_id") or not case.get("document_id")):
                raise RuntimeError("ReadOnlyReconciliationRequiresExistingRun")
            if client.probe("pins") != state["pins"]:
                raise RuntimeError("RuntimeChanged")
            _, sources = references_for(Path(state["source_root"]), [case], client)
            reference = merge_references(sources[case["checksum"]])
            if reference_summary(reference) != case["references"]:
                raise RuntimeError("ReferenceSnapshotChanged")
            original = Path(case["source"])
            if checksum(original) != case["checksum"]:
                raise RuntimeError("OriginalImageChanged")
            if not case["document_id"]:
                if case["state"] != "planned":
                    raise RuntimeError("UncertainUploadNeedsReadOnlyRecovery")
                case["state"] = "uploading"
                save(path, state)
                key = request_key(state, case, "upload", client)
                with original.open("rb") as stream:
                    uploaded, trace = client.request(
                        "POST",
                        "/api/v1/documents",
                        headers={"Idempotency-Key": key},
                        files={"file": (original.name, stream, "image/png")},
                    )
                if uploaded["checksum"] != case["checksum"]:
                    raise RuntimeError("UploadedChecksumMismatch")
                case.update(
                    document_id=uploaded["document_id"], state="planned", upload_trace=trace
                )
                save(path, state)
            if not case.get("run_id"):
                if blocked_submission(case):
                    raise RuntimeError("UncertainSubmissionNeedsReadOnlyRecovery")
                case["state"] = "submitting"
                save(path, state)
                result, trace = client.request(
                    "POST",
                    f"/api/v1/documents/{case['document_id']}/extract",
                    headers={"Idempotency-Key": request_key(state, case, "extract", client)},
                )
                case.update(
                    run_id=result["run_id"],
                    trace_id=trace,
                    state="polling",
                    runtime_epoch=state.get("active_runtime_epoch", "baseline"),
                )
                save(path, state)
            deadline = time.monotonic() + 900
            while True:
                run, _ = client.request("GET", f"/api/v1/runs/{case['run_id']}")
                if run["status"] in {"completed", "pending_review", "failed"}:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("ResultPending")
                time.sleep(5)
            case["server_status"] = run["status"]
            case["server_elapsed_seconds"] = server_elapsed_seconds(run)
            details = client.probe("run", run_id=case["run_id"], document_id=case["document_id"])
            if client.probe("pins") != state["pins"]:
                raise RuntimeError("RuntimeChanged")
            _, latest = references_for(Path(state["source_root"]), [case], client)
            if reference_summary(merge_references(latest[case["checksum"]])) != case["references"]:
                raise RuntimeError("ReferenceSnapshotChanged")
            case["calls"] = details["calls"]
            case["judgments"] = score_fields(details["invoice"], reference, details["decisions"])
            case["seconds"] = round(time.monotonic() - started, 2)
            if run["status"] == "failed":
                raise RuntimeError("RunFailed")
            if case["judgments"]["business_wrong_auto_passes"]:
                raise RuntimeError("IncorrectAutomaticAcceptance")
            case["state"] = "observed"
            save(path, state)
            print(
                json.dumps(
                    {
                        "sample": case["id"],
                        "state": case["state"],
                        "run_id": case["run_id"],
                        "status": run["status"],
                    }
                ),
                flush=True,
            )
        except Exception as error:
            case["state"] = "blocked"
            case["seconds"] = round(time.monotonic() - started, 2)
            state["blocked"] = {
                "sample": case["id"],
                "code": (
                    str(error)
                    if type(error) is RuntimeError and str(error).replace("_", "").isalnum()
                    else type(error).__name__
                ),
                "trace_id": getattr(error, "trace_id", None) or case.get("trace_id"),
                "error_type": getattr(error, "error_type", type(error).__name__),
            }
            save(path, state)
            break
    return report(folder, state)


def request_key(state, case, operation, client):
    secret = client.account["password"]
    message = f"{state['session']}:{case['checksum']}:{operation}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def execute():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "prepare",
            "align",
            "ai-null",
            "recheck",
            "reconcile",
            "audit",
            "apply-format-policy",
            "run",
            "report",
        ),
    )
    parser.add_argument("--source", type=Path, default=Path(r"C:\Users\ASUS\Desktop\发票生图"))
    parser.add_argument("--session")
    parser.add_argument("--batch", type=int, choices=range(5), default=0)
    parser.add_argument("--sample")
    parser.add_argument("--fields", nargs="+", choices=FIELDS)
    args = parser.parse_args()
    BASE.mkdir(parents=True, exist_ok=True)
    if args.action == "report":
        identity = (
            args.session
            or json.loads((BASE / "active.json").read_text(encoding="utf-8"))["session"]
        )
        folder = (BASE / identity).resolve()
        if not folder.is_relative_to(BASE.resolve()):
            raise ValueError("Session path outside private workspace")
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        print(json.dumps(report(folder, state), ensure_ascii=False, indent=2))
        return
    credentials = json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    client = AcceptanceClient(credentials["collector"])
    try:
        if args.action == "prepare":
            if (BASE / "active.json").is_file():
                raise ValueError(
                    "An acceptance session exists; reuse it rather than reset the budget"
                )
            folder, state = prepare(args.source, client)
            print(
                json.dumps(
                    {
                        "session": state["session"],
                        "images": len(state["cases"]),
                        "reference_fields": sum(c["human_fields"] for c in state["cases"]),
                    }
                )
            )
        else:
            identity = (
                args.session
                or json.loads((BASE / "active.json").read_text(encoding="utf-8"))["session"]
            )
            folder = (BASE / identity).resolve()
            if not folder.is_relative_to(BASE.resolve()):
                raise ValueError("Session path outside private workspace")
            state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
            if args.action in {"audit", "apply-format-policy"}:
                observations = audit_existing(state, client)
                if args.action == "apply-format-policy":
                    apply_format_policy(state, observations)
                state["latest_read_audit"] = observations
                save(folder / "state.json", state)
                report(folder, state)
                print(
                    json.dumps(
                        {
                            "session": identity,
                            "audited_runs": len(observations),
                            "blocked": state["blocked"],
                        }
                    )
                )
                return
            if args.action == "reconcile":
                if not can_reconcile_read(state):
                    raise ValueError("Only interrupted reads of an existing Run may be reconciled")
                old = state["blocked"]
                case = next(c for c in state["cases"] if c["id"] == old["sample"])
                client.request("GET", f"/api/v1/runs/{case['run_id']}")
                state.setdefault("read_reconciliations", []).append(old)
                state["blocked"] = None
                case["state"] = "polling"
                save(folder / "state.json", state)
                result = run_batch(
                    folder, state, client, case["batch"], only_case=case["id"], observe_only=True
                )
                print(
                    json.dumps(
                        {
                            "session": identity,
                            "readonly_reconciled": case["id"],
                            "blocked": result["blocked"],
                        }
                    )
                )
                if result["blocked"]:
                    raise SystemExit(2)
                return
            if args.action == "recheck":
                if not can_recheck_preflight(state):
                    raise ValueError("Cannot reset a submission or a failed Run")
                pins = client.probe("preflight")
                if pins["tenant_id"] != state["tenant_id"]:
                    raise ValueError("Trusted tenant changed")
                state["pins"] = pins
                state["blocked"] = None
                save(folder / "state.json", state)
                report(folder, state)
                print(json.dumps({"session": identity, "preflight_rechecked": True}))
                return
            if args.action in {"align", "ai-null"}:
                if any(c["state"] != "planned" or c.get("run_id") for c in state["cases"]):
                    raise ValueError("Reference alignment is only allowed before submissions")
                if args.action == "ai-null":
                    if not args.sample or not args.fields:
                        raise ValueError("AI null observations require a sample and field list")
                    selected = next(c for c in state["cases"] if c["id"] == args.sample)
                    selected["ai_null_hints"] = sorted(set(args.fields))
                    selected["ai_observation_kind"] = "original_image_null_placeholder_unconfirmed"
                _, sources = references_for(Path(state["source_root"]), state["cases"], client)
                for case in state["cases"]:
                    case["references"] = reference_summary(
                        merge_references(sources[case["checksum"]])
                    )
                state["reference_alignment_revision"] = (
                    state.get("reference_alignment_revision", 0) + 1
                )
                save(folder / "state.json", state)
                report(folder, state)
                print(
                    json.dumps(
                        {
                            "session": identity,
                            "aligned": True,
                            "revision": state["reference_alignment_revision"],
                        }
                    )
                )
                return
            result = run_batch(folder, state, client, args.batch)
            print(
                json.dumps(
                    {"session": identity, "states": result["states"], "blocked": result["blocked"]}
                )
            )
            if result["blocked"]:
                raise SystemExit(2)
    finally:
        client.close()


def main():
    with session_lock(BASE):
        execute()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(type(error).__name__) from None
