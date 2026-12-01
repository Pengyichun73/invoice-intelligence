"""真实运维登录后创建最新发布快照；不授权模型费用，不激活。"""

import argparse
import importlib.util
import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args()
    if args.report.exists():
        print(args.report.read_text(encoding="utf-8"))
        return 0
    request_key = uuid4().hex
    state = {"status": "reserved", "idempotency_key_hash": sha256(request_key.encode()).hexdigest(),
             "model_requests": 0, "activation_requested": False}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    try:
        with args.report.open("x", encoding="utf-8") as stream:
            json.dump(state, stream)
    except FileExistsError:
        print(args.report.read_text(encoding="utf-8"))
        return 0

    def save() -> None:
        args.report.write_text(json.dumps(state, ensure_ascii=True, indent=2), encoding="utf-8")

    stage = "authentication"
    try:
        spec = importlib.util.spec_from_file_location(
            "acceptance_auth", ROOT / "scripts/verify-acceptance-auth.py",
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("Trusted authentication helper unavailable")
        helpers = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helpers)
        token = helpers.token_for(
            "admin", (ROOT / "secrets/acceptance_admin_password.txt").read_text(
                encoding="utf-8",
            ).strip(),
        )
        root = "/api/v1/field-semantics/catalog-publications"
        with httpx.Client(base_url="http://127.0.0.1:8200", timeout=180, trust_env=False,
                          headers={"Authorization": "Bearer " + token}) as client:
            stage = "preview_latest"
            response = client.post(root + "/preview-latest")
            response.raise_for_status()
            preview = response.json()
            state.update(expected_digest=preview["digest"],
                         source_versions=preview["source_versions"],
                         runtime_versions=preview["runtime_versions"],
                         added_count=len(preview["added"]), retained_count=len(preview["retained"]),
                         conflict_count=len(preview["conflicts"]))
            if preview["conflicts"] or not preview["has_changes"]:
                state.update(status="preflight_blocked", reason_codes=preview["conflicts"])
                return 1
            stage = "create"
            state["status"] = "create_reserved"
            save()
            response = client.post(root, headers={"Idempotency-Key": request_key},
                                   json={"source_versions": preview["source_versions"],
                                         "expected_digest": preview["digest"],
                                         "reason": "按最新批准规则与当前模型建立独立发布；"
                                                   "不继承旧验收"})
            response.raise_for_status()
            created = response.json()
            state.update(publication_id=created["publication_id"], status=created["status"])
            save()
            if args.prepare:
                stage = "prepare"
                state["status"] = "prepare_reserved"
                save()
                response = client.post(root + "/" + state["publication_id"] + "/prepare")
                response.raise_for_status()
                prepared = response.json()
                state.update(status=prepared["status"], prepared=prepared["stages"]["prepare"])
        return 0
    except Exception as error:
        state.update(status="failed_or_unknown", stage=stage, error_type=type(error).__name__)
        if isinstance(error, httpx.HTTPStatusError):
            state["http_status"] = error.response.status_code
        return 1
    finally:
        save()
        print(json.dumps(state, ensure_ascii=True))


if __name__ == "__main__":
    raise SystemExit(main())
