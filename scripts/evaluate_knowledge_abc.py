"""C3离线入口：资格核验、已有判断重汇总、可恢复读取及L2/L3待授权计划。"""

import argparse
import asyncio
import json
from pathlib import Path

from knowledge_abc import (
    ABCManifest,
    CheckpointConflict,
    LocalABCCheckpoint,
    SavedJudgmentAdapter,
    build_plan,
    pending_call_plan,
    preflight,
    read_json,
    run_saved,
    summarize_saved,
)
from pydantic import ValidationError


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("preflight", "summarize", "replay", "plan"))
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--rows", type=Path, help="仅本地导出的A/B/C无值判断JSON数组")
    parser.add_argument("--checkpoint", type=Path, help="仅replay使用的私有本地检查点")
    parser.add_argument("--level", choices=("L2", "L3"), default="L2")
    parser.add_argument(
        "--output", type=Path, help="新报告文件，存在时拒绝覆盖；省略则输出安全摘要"
    )
    args = parser.parse_args(argv)
    try:
        inputs = {args.manifest.resolve()}
        if args.rows:
            inputs.add(args.rows.resolve())
        if args.checkpoint and args.checkpoint.resolve() in inputs:
            raise ValueError("checkpoint_overwrites_input")
        if args.output and args.output.resolve() in inputs | (
            {args.checkpoint.resolve()} if args.checkpoint else set()
        ):
            raise ValueError("output_overwrites_input")
        if args.output and args.output.exists():
            raise FileExistsError()
        manifest = ABCManifest.model_validate(read_json(args.manifest))
        if args.operation == "preflight":
            report = preflight(manifest)
        elif args.operation == "plan":
            report = {
                **pending_call_plan(manifest, level=args.level),
                "execution_bindings": build_plan(manifest),
            }
        else:
            if args.rows is None:
                raise ValueError("saved_rows_required")
            rows = read_json(args.rows)
            if not isinstance(rows, list):
                raise ValueError("saved_rows_must_be_array")
            if args.operation == "summarize":
                report = summarize_saved(manifest, rows)
            else:
                if args.checkpoint is None:
                    raise ValueError("checkpoint_required")
                report = asyncio.run(
                    run_saved(
                        manifest, SavedJudgmentAdapter(rows), LocalABCCheckpoint(args.checkpoint)
                    )
                )
        text = json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(text + "\n")
        else:
            print(text)
        if args.operation in {"summarize", "replay"}:
            return 0 if report.get("comparable_case_count") == len(manifest.cases) else 1
        return 0 if report["local_summary_ready"] else 1
    except (CheckpointConflict, ValidationError, ValueError, OSError, TypeError):
        # 不输出Pydantic input、原文件内容、路径或异常正文，防止私有导出材料泄露。
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "error_code": "invalid_or_incompatible_local_artifact",
                    "external_provider_calls": 0,
                    "business_acceptance_passed": False,
                }
            )
        )
        return 2
    except KeyboardInterrupt:
        print(
            json.dumps(
                {
                    "status": "cancelled",
                    "external_provider_calls": 0,
                    "business_acceptance_passed": False,
                }
            )
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
