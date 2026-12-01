"""隔离租户功能验证；摘要不包含业务值和认证凭据。"""

import argparse
import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[1]
TENANT = "memory-validation-20261007"
USERNAME = "memory-validation-20261007"
INDEX = "isolated-reuse-4.0.0-20261007-v1"
STATE = ROOT / ".data/run/memory-reuse-validation-20261007.json"
API = "http://127.0.0.1:8200"
REALM = "http://127.0.0.1:18080/admin/realms/invoice-acceptance"


def read_gold(state):
    token = token_for("admin", (ROOT / "secrets/acceptance_admin_password.txt").read_text(encoding="utf-8").strip())
    with httpx.Client(base_url=API, headers={"Authorization": "Bearer " + token}, timeout=20) as production:
        gold = request(production, "GET", f"/api/v1/memory/gold/{state['gold_reference']['document_id']}/frozen")
    if gold["gold_checksum"] != state["gold_reference"]["gold_checksum"]:
        raise RuntimeError("Gold changed during validation")
    return gold


def equivalent(path, value, expected):
    from invoice_intelligence.domain.amounts import AMOUNT_FIELDS, parse_amount
    from invoice_intelligence.domain.value_comparison import PARTY_NAME_FIELDS, comparable_party_name
    if path in AMOUNT_FIELDS:
        return parse_amount(str(value)) == parse_amount(str(expected)) if value is not None and expected is not None else value == expected
    if path in PARTY_NAME_FIELDS and isinstance(value, str) and isinstance(expected, str):
        return comparable_party_name(value) == comparable_party_name(expected)
    return value == expected


def request(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    if response.status_code >= 400:
        raise RuntimeError(f"{method} {path.split('?')[0]} HTTP {response.status_code}; trace={response.headers.get('x-trace-id', 'missing')}")
    return response.json() if response.content else None


def token_for(username, password):
    spec = importlib.util.spec_from_file_location("acceptance_auth", ROOT / "scripts/verify-acceptance-auth.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.token_for(username, password)


def login():
    secret = (ROOT / "secrets/keycloak_admin_password.txt").read_text(encoding="utf-8").strip()
    env = dict(line.split("=", 1) for line in (ROOT / ".env.compose").read_text(encoding="utf-8-sig").splitlines()
               if "=" in line and not line.startswith("#"))
    master = httpx.post("http://127.0.0.1:18080/realms/master/protocol/openid-connect/token",
                        data={"client_id": "admin-cli", "grant_type": "password",
                              "username": env["KEYCLOAK_ADMIN_USERNAME"], "password": secret}, timeout=15)
    if master.status_code != 200:
        raise RuntimeError(f"Identity administration HTTP {master.status_code}")
    password = hmac.new(secret.encode(), (TENANT + ":validation-only").encode(), hashlib.sha256).hexdigest()
    with httpx.Client(base_url=REALM, headers={"Authorization": "Bearer " + master.json()["access_token"]}, timeout=20) as identity:
        existing = request(identity, "GET", "/users", params={"username": USERNAME, "exact": "true"})
        if not existing:
            request(identity, "POST", "/users", json={"username": USERNAME, "enabled": True,
                    "attributes": {"tenant_id": [TENANT], "reviewer_id": [USERNAME]}})
            existing = request(identity, "GET", "/users", params={"username": USERNAME, "exact": "true"})
        user = existing[0]
        if user.get("attributes", {}).get("tenant_id") != [TENANT]:
            raise RuntimeError("Validation identity tenant mismatch")
        request(identity, "PUT", f"/users/{user['id']}", json={
            "firstName": "Validation", "lastName": "Isolated", "email": USERNAME + "@example.invalid",
            "emailVerified": True, "requiredActions": [],
        })
        request(identity, "PUT", f"/users/{user['id']}/reset-password", json={"type": "password", "value": password, "temporary": False})
        admins = request(identity, "GET", "/users", params={"username": "admin", "exact": "true"})
        roles = request(identity, "GET", f"/users/{admins[0]['id']}/role-mappings/realm")
        request(identity, "POST", f"/users/{user['id']}/role-mappings/realm", json=roles)
    return token_for(USERNAME, password)


def save(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preflight", "extract", "status", "review", "bindings", "admit"])
    parser.add_argument("--file", type=Path)
    parser.add_argument("--details", action="store_true")
    args = parser.parse_args()
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"tenant": TENANT, "index": INDEX, "runs": []}
    if state["tenant"] != TENANT:
        raise RuntimeError("Validation state tenant mismatch")
    token = login()
    with httpx.Client(base_url=API, headers={"Authorization": "Bearer " + token}, timeout=190) as client:
        if args.action == "preflight":
            admin_token = token_for("admin", (ROOT / "secrets/acceptance_admin_password.txt").read_text(encoding="utf-8").strip())
            with httpx.Client(base_url=API, headers={"Authorization": "Bearer " + admin_token}, timeout=20) as production:
                versions = request(production, "GET", "/api/v1/memory/indexes")["versions"]
                definitions = [request(production, "GET", "/api/v1/memory/indexes/" + quote(version)) for version in versions]
                active = next(item for item in definitions if item["is_active"])
                gold = request(production, "GET", "/api/v1/memory/gold/66214643-c3a5-483b-8654-caab724be78c/frozen")
                state["gold_reference"] = {"document_id": gold["document_id"], "document_checksum": gold["document_checksum"],
                                           "gold_checksum": gold["gold_checksum"], "status": gold["status"]}
                print(json.dumps({"gold_status": gold["status"], "gold_field_keys": {key: list(value) for key, value in gold["fields"].items()}}, ensure_ascii=False))
            isolated = request(client, "GET", "/api/v1/memory/indexes")["versions"]
            if INDEX not in isolated:
                spec = {key: active[key] for key in ("schema_version", "dense_model_version", "sparse_model_version", "rerank_model_version", "prompt_version")}
                spec.update(index_version=INDEX, reason="独立租户同图记忆复用功能验证，不用于生产")
                request(client, "POST", "/api/v1/memory/indexes/rebuild", json=spec,
                        headers={"Idempotency-Key": "reuse-validation-index-v1"})
            index = request(client, "GET", f"/api/v1/memory/indexes/{INDEX}")
            if not index["is_active"]:
                request(client, "POST", f"/api/v1/memory/indexes/{INDEX}/activate")
            definitions = request(client, "GET", "/api/v1/field-semantics")["definitions"]
            semantic_version = INDEX + "-semantics"
            semantic_versions = request(client, "GET", "/api/v1/field-semantics/indexes")["versions"]
            if semantic_version not in semantic_versions:
                request(client, "POST", "/api/v1/field-semantics/indexes/rebuild", json={
                    "index_version": semantic_version, "schema_version": "4.0.0",
                    "catalog_version": definitions[0]["catalog_version"],
                    "dense_model_version": active["dense_model_version"], "sparse_model_version": None,
                })
            semantic = request(client, "GET", f"/api/v1/field-semantics/indexes/{semantic_version}")
            if semantic["pending_count"]:
                request(client, "POST", f"/api/v1/field-semantics/indexes/{semantic_version}/project", json={"limit": 100})
            if not semantic["is_active"]:
                request(client, "POST", f"/api/v1/field-semantics/indexes/{semantic_version}/activate")
            state["production_index_unchanged"] = active["index_version"]
            save(state)
            print(json.dumps({"tenant": TENANT, "index": INDEX, "isolated_active": True, "new_runs": len(state["runs"])}, ensure_ascii=False))
        elif args.action == "extract":
            if not args.file or len(state["runs"]) >= 10:
                raise RuntimeError("File missing or extraction quota exhausted")
            raw = args.file.read_bytes()
            checksum = hashlib.sha256(raw).hexdigest()
            ordinal = len(state["runs"]) + 1
            document = request(client, "POST", "/api/v1/documents", files={"file": (args.file.name, raw, "image/png")},
                               headers={"Idempotency-Key": "reuse-validation-upload-" + checksum})
            run = request(client, "POST", f"/api/v1/documents/{document['document_id']}/extract",
                          headers={"Idempotency-Key": f"reuse-validation-extract-{ordinal}"})
            state["runs"].append({"run_id": run["run_id"], "document_id": document["document_id"],
                                  "checksum": checksum, "filename": args.file.name, "ordinal": ordinal})
            save(state)
            print(json.dumps({"run_id": run["run_id"], "status": run["status"], "new_runs": len(state["runs"])}, ensure_ascii=False))
        elif args.action == "review":
            run = state["runs"][-1]
            gold = read_gold(state)
            if gold["document_checksum"] != run["checksum"]:
                raise RuntimeError("Gold does not refer to the extracted original")
            review = request(client, "GET", "/api/v1/reviews/" + run["run_id"])
            invoice = review["current_invoice"]
            expected = {path: item["value"] for path, item in gold["fields"].items()}
            # 原图入账日期没有时间，不使用历史标注中的午夜。
            expected["bookkeeping_datetime"] = None
            mismatches = [path for path in expected if not equivalent(path, invoice.get(path), expected[path])]
            print(json.dumps({"run_id": run["run_id"], "gold_differences": mismatches}, ensure_ascii=False))
            if any(path not in {"bookkeeping_datetime"} for path in mismatches):
                raise RuntimeError("Original/Gold/current-value adjudication required for " + ",".join(mismatches))
            requested = [item["field_path"] for item in review["request"]["fields"] if item["field_path"] is not None]
            corrected = {**invoice, **{path: expected[path] for path in mismatches if path in requested}}
            correction = {"fields": [{"field_path": path,
                             "action": "correct" if path in mismatches else "confirm_correct",
                             "reason": "隔离功能验证：核对原图及冻结标注；日期无时间保留空值"}
                            for path in requested], "field_bindings": [], "corrected_invoice": corrected}
            operation = "resume" if review["status"] == "claimed" and review.get("can_resume") else "claim"
            claimed = request(client, "POST", f"/api/v1/reviews/{run['run_id']}/{operation}", json={"expected_revision": review["revision"], **({"lease_seconds": 600} if operation == "claim" else {})})
            submitted = request(client, "POST", f"/api/v1/reviews/{run['run_id']}/submit",
                                json={"expected_revision": claimed["task"]["revision"], "lease_token": claimed["lease_token"], "correction": correction},
                                headers={"Idempotency-Key": "reuse-validation-review-fields-only-" + run["run_id"]})
            run["explicit_simulated_fields"] = requested
            run["first_pending_fields"] = [item["field_path"] for item in review["request"]["fields"]]
            save(state)
            print(json.dumps({"run_id": run["run_id"], "review_status": submitted["task"]["status"], "execution": submitted["execution_status"]}, ensure_ascii=False))
        elif args.action == "bindings":
            run = state["runs"][-1]
            review = request(client, "GET", "/api/v1/reviews/" + run["run_id"])
            from invoice_intelligence.domain.field_semantics import compact_field_label
            # 仅对已看过的隔离原件做显式模拟裁决，不作为运行时标签规则。
            mapped = {compact_field_label(label): path for label, path in {
                "采购方式": "invoice_collection_type_desc", "采票号": "invoice_number",
                "DN/CN标识": "is_seal", "价税合计 (小写)": "invoice_total_tax_price",
                "入账日期": "bookkeeping_datetime",
            }.items()}
            ignored = {compact_field_label(label) for label in ("其他", "规格型号", "开票人", "开票单位(盖章)")}
            decisions = []
            for item in review["request"]["field_bindings"]:
                label = compact_field_label(item["observed_label"])
                if label in mapped:
                    path = mapped[label]
                    candidates = [(i, candidate) for i, candidate in enumerate(item["association_candidates"])
                                  if candidate["field_path"] == path and equivalent(path, candidate["value_text"], review["current_invoice"][path])]
                    boxes = {tuple(candidate["value_box"]) for _, candidate in candidates}
                    decision = {"evidence_id": item["evidence_id"], "action": "map", "selected_canonical_field_path": path,
                                "reason": "隔离模拟裁决：依据当前原图标签及所属数据，不批准长期别名"}
                    if len(candidates) == 1 and len(boxes) == 1:
                        decision["selected_association_index"] = candidates[0][0]
                    decisions.append(decision)
                elif label in ignored:
                    decisions.append({"evidence_id": item["evidence_id"], "action": "ignore",
                                      "reason": "隔离原件核对：该标签不单独映射18字段，不作为角色或金额归属证明"})
                else:
                    raise RuntimeError("Unadjudicated label: " + label)
            operation = "resume" if review.get("can_resume") else "claim"
            claimed = request(client, "POST", f"/api/v1/reviews/{run['run_id']}/{operation}",
                              json={"expected_revision": review["revision"], **({"lease_seconds": 600} if operation == "claim" else {})})
            result = request(client, "POST", f"/api/v1/reviews/{run['run_id']}/submit",
                             json={"expected_revision": claimed["task"]["revision"], "lease_token": claimed["lease_token"],
                                   "correction": {"fields": [], "field_bindings": decisions}},
                             headers={"Idempotency-Key": "reuse-validation-labels-" + run["run_id"]})
            print(json.dumps({"run_id": run["run_id"], "explicit_bindings": len(decisions), "execution": result["execution_status"]}, ensure_ascii=False))
        elif args.action == "admit":
            run = state["runs"][-1]
            admissions = request(client, "GET", "/api/v1/memory/admissions", params={"run_id": run["run_id"], "limit": 100})["items"]
            if not admissions:
                raise RuntimeError("Review facts have not materialized into admission candidates")
            pending = [{"admission_id": item["admission_id"], "expected_revision": item["revision"]} for item in admissions if item["status"] != "approved"]
            if pending:
                result = request(client, "POST", "/api/v1/memory/admissions/batch/approve",
                                 json={"items": pending, "reason": "独立验证租户：依据原图及冻结标注模拟准入；不迁移正式租户"},
                                 headers={"Idempotency-Key": "reuse-validation-admit-" + run["run_id"]})
                print(json.dumps({"admission_result_keys": list(result)}, ensure_ascii=False))
            result = request(client, "POST", f"/api/v1/memory/indexes/{INDEX}/project", json={"limit": 100})
            print(json.dumps({"projection": result}, ensure_ascii=False))
            index = request(client, "GET", f"/api/v1/memory/indexes/{INDEX}")
            print(json.dumps({"index_counts": index["projection_counts"]}, ensure_ascii=False))
        else:
            for run in state["runs"]:
                result = request(client, "GET", "/api/v1/runs/" + run["run_id"])
                summary = {"run_id": run["run_id"], "status": result["status"]}
                if result["status"] == "pending_review":
                    review = request(client, "GET", "/api/v1/reviews/" + run["run_id"])
                    summary["review_fields"] = [{"field": item["field_path"], "rules": item["triggered_rules"]} for item in review["request"]["fields"]]
                    summary["binding_count"] = len(review["request"]["field_bindings"])
                    summary["global_review_rules"] = [item["triggered_rules"] for item in review["request"]["fields"] if item["field_path"] is None]
                    summary["bindings"] = [{"label": item["observed_label"], "verified": item["association_verified"],
                                            "status": (item.get("binding_decision") or {}).get("status"),
                                            "selected": (item.get("binding_decision") or {}).get("selected_canonical_field_path"),
                                            "reasons": item.get("association_reason_codes", [])}
                                           for item in review["request"]["field_bindings"]]
                    if not args.details:
                        summary.pop("bindings")
                        summary["review_fields"] = [item["field"] for item in summary["review_fields"]]
                print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Validation blocked: {type(error).__name__}: {error}")
        raise SystemExit(1) from None
