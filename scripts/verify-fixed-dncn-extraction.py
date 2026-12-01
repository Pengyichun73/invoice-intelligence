"""固定隔离验证的单次提交及只读结果核对；不输出业务值或凭据。"""

import argparse
import hashlib
import hmac
import importlib.util
import json
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".data/run/memory-reuse-validation-20261007.json"
TENANT = "memory-validation-20261007"
INDEX = "isolated-reuse-4.0.0-20261007-v2-dncn"
STRATEGY = "fixed-isolated-extraction-v5-full-semantics"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("submit", "status", "verify"))
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location(
        "reuse_helpers", ROOT / "scripts/validate-memory-reuse.py"
    )
    assert spec is not None and spec.loader is not None
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    state = json.loads(STATE.read_text(encoding="utf-8"))
    if state["tenant"] != TENANT:
        raise RuntimeError("Validation tenant mismatch")
    secret = (ROOT / "secrets/keycloak_admin_password.txt").read_text(encoding="utf-8").strip()
    password = hmac.new(
        secret.encode(), (TENANT + ":validation-only").encode(), hashlib.sha256
    ).hexdigest()
    token = helpers.token_for(TENANT, password)
    with httpx.Client(
        base_url=helpers.API, headers={"Authorization": "Bearer " + token}, timeout=190
    ) as client:
        if args.action == "submit":
            if any(r.get("fixed_strategy") == STRATEGY for r in state["runs"]):
                raise RuntimeError("This strategy has already been submitted")
            ordinal = len(state["runs"]) + 1
            source = state["runs"][1]
            original = Path("C:/Users/ASUS/Desktop/发票生图") / source["filename"]
            if hashlib.sha256(original.read_bytes()).hexdigest() != source["checksum"]:
                raise RuntimeError("Source image checksum changed")
            result = helpers.request(
                client,
                "POST",
                f"/api/v1/documents/{source['document_id']}/extract",
                headers={"Idempotency-Key": "reuse-validation-extract-full-semantics-v5"},
            )
            state["runs"].append(
                {
                    **{k: source[k] for k in ("document_id", "checksum", "filename")},
                    "run_id": result["run_id"],
                    "ordinal": ordinal,
                    "fixed_index": INDEX,
                    "fixed_strategy": STRATEGY,
                }
            )
            helpers.save(state)
            print(
                json.dumps(
                    {
                        "run_id": result["run_id"],
                        "status": result["status"],
                        "extraction_count": len(state["runs"]),
                    }
                )
            )
            return
        run = state["runs"][-1]
        if run.get("fixed_index") != INDEX:
            raise RuntimeError("Fixed validation Run missing")
        result = helpers.request(client, "GET", "/api/v1/runs/" + run["run_id"])
        if args.action == "status":
            print(json.dumps({k: result.get(k) for k in ("run_id", "status", "failure_message")}))
            return
        gold = helpers.read_gold(state)
        review = helpers.request(client, "GET", "/api/v1/reviews/" + run["run_id"])
        invoice = review["current_invoice"]
        expected = {path: item["value"] for path, item in gold["fields"].items()}
        expected["bookkeeping_datetime"] = None
        mismatches = [
            path
            for path in expected
            if not helpers.equivalent(path, invoice.get(path), expected[path])
        ]
        print(
            json.dumps(
                {
                    "run_id": run["run_id"],
                    "status": result["status"],
                    "target_matches_gold": "is_seal" not in mismatches,
                    "value_mismatch_fields": mismatches,
                    "review_payload_keys": list(review),
                }
            )
        )


if __name__ == "__main__":
    main()
