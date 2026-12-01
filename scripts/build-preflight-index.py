"""真实 admin 登录后登记非活动预检索引；不修订来源、不重试失败、不激活。"""

import argparse
import importlib.util
import json
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--index-version", default="case-5.0.0-demo-20261008-batch5-v2")
    args = parser.parse_args()
    if args.index_version == "case-5.0.0-demo-20261008-batch5-v1":
        raise SystemExit("历史 v1 不允许修改")
    spec = importlib.util.spec_from_file_location(
        "auth_helpers", ROOT / "scripts/verify-acceptance-auth.py"
    )
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    token = helpers.token_for(
        "admin",
        (ROOT / "secrets/acceptance_admin_password.txt").read_text(encoding="utf-8").strip(),
    )
    with httpx.Client(
        base_url="http://127.0.0.1:8200", timeout=60, headers={"Authorization": f"Bearer {token}"}
    ) as client:
        original = client.get("/api/v1/memory/indexes/case-5.0.0-demo-20261008-batch5-v1")
        original.raise_for_status()
        binding = original.json()
        response = client.get(f"/api/v1/memory/indexes/{args.index_version}")
        if response.status_code == 404 and args.write:
            body = {
                key: binding[key]
                for key in (
                    "schema_version",
                    "dense_model_version",
                    "sparse_model_version",
                    "rerank_model_version",
                    "prompt_version",
                )
            }
            body.update(
                index_version=args.index_version, reason="来源预检合格成员构建，历史索引不重试"
            )
            response = client.post(
                "/api/v1/memory/indexes/rebuild",
                json=body,
                headers={"Idempotency-Key": f"source-preflight:{args.index_version}"},
            )
        response.raise_for_status()
        data = response.json()
        for _ in range(12):
            if not args.write or not (
                data["projection_counts"]["pending"] or data["projection_counts"]["processing"]
            ):
                break
            time.sleep(2)
            response = client.get(f"/api/v1/memory/indexes/{args.index_version}")
            response.raise_for_status()
            data = response.json()
        report = data.get("source_preflight") or {}
        health = client.get(f"/api/v1/memory/indexes/{args.index_version}/health")
        health.raise_for_status()
        print(
            json.dumps(
                {
                    "index_version": data["index_version"],
                    "active": data["is_active"],
                    "counts": data["projection_counts"],
                    "preflight": report,
                    "effective_mode": data["effective_memory_mode"],
                    "health": health.json(),
                },
                ensure_ascii=True,
            )
        )


if __name__ == "__main__":
    main()
