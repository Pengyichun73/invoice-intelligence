"""以既有admin认证只读核验冲突证据响应，不打印业务值。"""

import argparse
import importlib.util
import json
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--status", choices=("open", "resolved", "dismissed", "all"), default="open")
    args = parser.parse_args()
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
        base_url="http://127.0.0.1:8200", timeout=120, headers={"Authorization": f"Bearer {token}"}
    ) as client:
        response = client.get(
            "/api/v1/field-semantics/conflicts", params={"status": ["open", "resolved", "dismissed"] if args.status == "all" else args.status, "limit": 20}
        )
        response.raise_for_status()
        result = []
        for row in response.json()["items"]:
            summary = row.get("evidence_summary") or {}
            result.append(
                {
                    "conflict_id": row["conflict_id"],
                    "status": row["status"],
                    "candidate_fields": row["candidate_field_paths"],
                    "source_count": len(summary.get("sources", [])),
                    "evidence_available": summary.get("evidence_available", False),
                    "selectable_field_paths": summary.get("selectable_field_paths", []),
                    "next_action": summary.get("next_action"),
                    "sources": [
                        {
                            "run_id": source["run_id"],
                            "document_id": source["document_id"],
                            "example_id": source["example_id"],
                            "evidence_id": source["evidence_id"],
                            "has_label": bool(source["observed_label"]),
                            "has_semantic_path": bool(source["semantic_path"]),
                            "has_label_box": bool(source["label_box"]),
                            "has_value_box": bool(source["value_box"]),
                            "qualification_status": source["qualification_status"],
                        }
                        for source in summary.get("sources", [])
                    ],
                }
            )
        print(
            json.dumps(
                {
                    "http_status": response.status_code,
                    "items": result,
                    "next_cursor": response.json().get("next_cursor"),
                },
                ensure_ascii=True,
            )
        )


if __name__ == "__main__":
    main()
