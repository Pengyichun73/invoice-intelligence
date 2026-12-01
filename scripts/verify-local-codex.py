"""经授权执行有界本地模型验收，仅保存脱敏指标，不创建业务Run。"""

import argparse
import asyncio
import json
import logging
import time
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict

from invoice_intelligence.config.local_credentials import local_codex_api_key
from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.extraction import VisionPromptContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.corrections.redaction import PatternSensitiveDataRedactor
from invoice_intelligence.infrastructure.observability.retrieval import ContextVarRetrievalTelemetry
from invoice_intelligence.infrastructure.qwen.client import QwenRemoteClient, QwenRequestBudget
from invoice_intelligence.infrastructure.qwen.redaction import QwenPayloadGuard
from invoice_intelligence.infrastructure.qwen.vision import QwenVisionExtractionProvider


class ConnectionCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["ok"]


async def verify(args: argparse.Namespace) -> int:
    if args.report.exists():
        print(args.report.read_text(encoding="utf-8"))
        return 0
    credential = local_codex_api_key()
    if credential is None:
        raise ValueError("LOCAL_CODEX_API_KEY is required")
    image = None
    if args.image:
        if args.image.stat().st_size > 20_000_000:
            raise ValueError("Image exceeds verification byte limit")
        with Image.open(args.image) as opened:
            if opened.format != "PNG" or opened.width * opened.height > 20_000_000:
                raise ValueError("Verification requires a bounded PNG image")
            opened.verify()
            width, height = opened.size
        image = VisionImage(args.image.read_bytes(), "image/png", 1, width, height)
    telemetry = ContextVarRetrievalTelemetry()
    client = QwenRemoteClient(
        api_key=credential.get_secret_value(), compatible_base_url=args.base_url,
        rerank_base_url=None, timeout_seconds=args.timeout_seconds,
        max_retries=args.max_retries, max_concurrency=1,
        requests_per_minute=30, backoff_base_seconds=2, backoff_max_seconds=30,
        circuit_failure_threshold=3, circuit_recovery_seconds=30, audit_enabled=False,
        chat_protocol=args.protocol, reasoning_effort=getattr(args, "reasoning_effort", "medium"), telemetry=telemetry,
    )
    report = {
        "model": args.model, "reasoning_effort": getattr(args, "reasoning_effort", "medium"), "protocol": args.protocol,
        "image_checksum": sha256(image.content).hexdigest() if image else None,
        "status": "in_progress", "maximum_sends": (2 if image else 1) * (args.max_retries + 1),
        "stages": [],
        "started_at_ms": int(time.time() * 1000),
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    # 排他创建作为本次验证身份；超时或中断后重复执行只能读取，不再次发送。
    try:
        with args.report.open("x", encoding="utf-8") as stream:
            json.dump(report, stream)
    except FileExistsError:
        await client.aclose()
        print(args.report.read_text(encoding="utf-8"))
        return 0

    def save():
        args.report.write_text(json.dumps(report, ensure_ascii=True, indent=2), encoding="utf-8")

    stage = None
    verification_budget = None
    original_audit = client._audit

    def capture_audit(operation, model, started_at, outcome, error=None, response=None, **kwargs):
        original_audit(
            operation, model, started_at, outcome, error, response, **kwargs,
        )
        if stage is not None:
            details = client._error_details(error)
            remote_id = details.get("remote_request_id") or client._safe_request_id(
                getattr(response, "_request_id", None),
            )
            item = {
                "outcome": outcome,
                "attempt_number": kwargs.get("attempt_number"),
                "elapsed_ms": round((time.monotonic() - started_at) * 1000),
                **{key: value for key, value in details.items() if key in {
                    "remote_status_code", "remote_error_code", "remote_error_type",
                    "remote_request_id",
                }},
                "gateway_request_id_returned": bool(remote_id),
            }
            if remote_id:
                item["remote_request_id"] = remote_id
            if response is not None:
                item["response_reference"] = client._safe_request_id(client._request_id(response))
            stage.setdefault("attempts", []).append(item)
            save()

    client._audit = capture_audit
    started = time.monotonic()
    try:
        for name in ("text", "vision") if image else ("text",):
            stage = {"stage": name, "status": "in_progress", "reserved_sends": 1}
            verification_budget = QwenRequestBudget(args.max_retries + 1)
            stage["reserved_sends"] = verification_budget.limit
            report["stages"].append(stage)
            save()
            started = time.monotonic()
            with telemetry.bind(name, "isolated-local-verification"):
                if name == "text":
                    result = await client.parse_chat(
                        operation="connection_verification", model=args.model,
                        messages=[{"role": "user", "content": 'Return {"status":"ok"}.'}],
                        response_format=ConnectionCheck,
                        request_budget=verification_budget,
                    )
                    if not isinstance(result.choices[0].message.parsed, ConnectionCheck):
                        raise ValueError("Text contract invalid")
                else:
                    provider = QwenVisionExtractionProvider(
                        client=client, model=args.model, schema_max_retries=0,
                        payload_guard=QwenPayloadGuard(
                            allow_vision_images=True,
                            correction_redactor=PatternSensitiveDataRedactor(
                                policy="mask", field_patterns=(".*",), hash_salt=None,
                                redact_reason=True,
                            ),
                        ),
                    )
                    # 所有传输及图片恢复共用本阶段发送上限，结果不明时禁止额外发送。
                    original_create = client.create_chat

                    async def single_send(**kwargs):
                        kwargs["request_budget"] = verification_budget
                        return await original_create(**kwargs)

                    client.create_chat = single_send
                    extraction = await provider.extract(
                        (image,), InvoiceExtraction, VisionPromptContext(),
                        "isolated-local-model-verification",
                    )
                    if not isinstance(extraction.invoice, InvoiceExtraction):
                        raise ValueError("Invoice contract invalid")
                    stage["field_count"] = len(InvoiceExtraction.model_fields)
                    stage["non_null_fields"] = sum(
                        value is not None for value in extraction.invoice.model_dump().values()
                    )
                    stage["evidence_count"] = len(extraction.field_evidence)
                    stage["anomaly_count"] = len(extraction.anomalies)
            stage.update(
                status="passed", elapsed_ms=round((time.monotonic() - started) * 1000),
                actual_sends=verification_budget.used,
                usage=asdict(telemetry.snapshot(name)),
            )
            save()
        report["status"] = "passed"
        return_code = 0
    except Exception as exc:
        report["status"] = "failed_or_unknown"
        if stage is not None:
            cause = exc
            safe_error = {}
            for _ in range(6):
                details = client._error_details(cause)
                safe_error.update({key: value for key, value in details.items() if key in {
                    "remote_status_code", "remote_error_code", "remote_error_type",
                    "remote_request_id",
                }})
                if cause.__cause__ is None:
                    break
                cause = cause.__cause__
            stage.update(
                status="failed_or_unknown", error_type=type(exc).__name__,
                actual_sends=verification_budget.used if verification_budget else 0,
                elapsed_ms=round((time.monotonic() - started) * 1000),
                usage=asdict(telemetry.snapshot(stage["stage"])),
                **safe_error,
            )
        return_code = 1
    finally:
        report["finished_at_ms"] = int(time.time() * 1000)
        save()
        await client.aclose()
    print(json.dumps(report, ensure_ascii=True))
    return return_code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=Path)
    parser.add_argument("--model", default="gpt-5.6-luna")
    parser.add_argument("--reasoning-effort", choices=("none", "low", "medium", "high"), default="medium")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:11341/v1")
    parser.add_argument("--max-retries", type=int, choices=(0, 1, 2), default=0)
    parser.add_argument("--timeout-seconds", type=int, choices=range(1, 601), default=120,
                        metavar="1..600")
    parser.add_argument("--protocol", choices=("openai_chat", "openai_responses"),
                        default="openai_chat")
    logging.disable(logging.CRITICAL)
    try:
        raise SystemExit(asyncio.run(verify(parser.parse_args())))
    except (ValueError, OSError) as error:
        print(json.dumps({"status": "preflight_failed", "error_type": type(error).__name__}))
        raise SystemExit(1) from None
