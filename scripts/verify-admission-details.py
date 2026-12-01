"""使用可信管理员只读验证准入详情，不输出业务值或认证信息。"""

import importlib.util
import argparse
import json
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, default=ROOT / ".data/run/source-case-diagnostics-2026-10-09.json")
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location(
        "auth_helpers", ROOT / "scripts/verify-acceptance-auth.py"
    )
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    token = helpers.token_for(
        "admin", (ROOT / "secrets/acceptance_admin_password.txt").read_text(encoding="utf-8").strip()
    )
    source = json.loads(args.report.read_text(
        encoding="utf-8-sig"
    ))
    wanted = {item["example_id"] for item in source["items"]}
    results = []
    with httpx.Client(base_url="http://127.0.0.1:8200", timeout=60,
                      headers={"Authorization": f"Bearer {token}"}) as client:
        cursor = None
        for _ in range(10):
            response = client.get("/api/v1/memory/admissions", params={
                "limit": 100, **({"cursor": cursor} if cursor else {})
            })
            response.raise_for_status()
            page = response.json()
            for item in page["items"]:
                if item["example_id"] not in wanted:
                    continue
                detail = client.get(f'/api/v1/memory/admissions/{item["admission_id"]}')
                results.append({"example_id": item["example_id"], "status_code": detail.status_code,
                                "trace_id": detail.headers.get("X-Trace-ID")})
                wanted.remove(item["example_id"])
            cursor = page.get("next_cursor")
            if not cursor or not wanted:
                break
    print(json.dumps({"checked": len(results), "missing": len(wanted), "results": results}))
    if wanted or any(item["status_code"] != 200 for item in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
