"""Central logging configuration."""

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from logging.config import dictConfig
from pathlib import Path
from typing import Any

from invoice_intelligence.config.settings import Environment, Settings
from invoice_intelligence.diagnostics.schema import safe_schema_diagnostics

_COMPONENT_NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_SQLSTATE = re.compile(r"^[0-9A-Z]{5}$")
_SHANGHAI_TIMEZONE = timezone(timedelta(hours=8), "Asia/Shanghai")


def _shanghai_timestamp(created: float) -> str:
    value = datetime.fromtimestamp(created, _SHANGHAI_TIMEZONE)
    offset = value.strftime("%z")
    return f"{value.strftime('%Y:%m:%d %H:%M:%S')} {offset[:-2]}:{offset[-2:]}"


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _prune_stale_files(directory: Path, component: str, retention_days: int) -> None:
    """Remove only old files from stopped processes in this component directory."""
    filename = re.compile(rf"^{re.escape(component)}-(\d+)\.jsonl(?:\.\d+)?$")
    cutoff = time.time() - retention_days * 86_400
    for path in directory.iterdir():
        match = filename.fullmatch(path.name)
        if match is None or not path.is_file():
            continue
        try:
            if path.stat().st_mtime < cutoff and not _process_alive(int(match.group(1))):
                path.unlink()
        except OSError:
            continue

_SAFE_EXTRA_FIELDS = (
    "evidence_misses", "evidence_hits", "evidence_waits", "evidence_bypasses",
    "source_resolution_ms", "source_resolution_calls",
    "source_database_ms", "source_database_calls",
    "artifact_read_ms", "artifact_read_calls", "artifact_parse_ms", "artifact_parse_calls",
    "source_structure_ms", "source_structure_calls",
    "projection_verification_ms", "projection_verification_calls",
    "provider",
    "protocol",
    "source_type",
    "source_id",
    "call_number",
    "provider_name",
    "provider_version",
    "model_version",
    "config_version",
    "trace_id",
    "trace_ids",
    "span_id",
    "parent_span_id",
    "stage",
    "operation",
    "model",
    "outcome",
    "latency_ms",
    "queue_wait_ms",
    "duration_ms",
    "request_id",
    "error_type",
    "error_source_function",
    "error_source_line",
    "reference_error_code",
    "cause_type",
    "failure_kind",
    "failure_stage",
    "response_contract_valid",
    "artifact_id",
    "artifact_checksum",
    "artifact_status",
    "request_sent",
    "db_driver_error_type",
    "db_connection_invalidated",
    "db_sqlstate",
    "http_method",
    "http_route",
    "validation_error_type",
    "validation_error_count",
    "request_attempts",
    "request_limit",
    "remote_status_code",
    "remote_error_code",
    "remote_error_type",
    "remote_error_param",
    "remote_request_id",
    "original_image_bytes",
    "remote_image_bytes",
    "remote_max_width",
    "remote_max_height",
    "status_code",
    "candidate_count",
    "document_id",
    "run_id",
    "job_id",
    "variant",
    "case_count",
    "case_index",
    "focus_count",
    "retrieval_count",
    "checkpoint_hit",
    "retry_scheduled",
    "next_attempt_at",
    "blocker_count",
    "flow_acceptance_passed",
    "batch_id",
    "file_id",
    "recovery_id",
    "page_count",
    "page_number",
    "page_quality",
    "ocr_call_count",
    "ocr_total_latency_ms",
    "ocr_page_latency_ms",
    "ocr_success_count",
    "ocr_timeout_count",
    "ocr_circuit_open_count",
    "ocr_schema_error_count",
    "ocr_other_error_count",
    "text_box_count",
    "empty_ocr_rate_numerator",
    "empty_ocr_rate_denominator",
    "raw_observation_count",
    "bound_field_count",
    "field_path",
    "comparison_phase",
    "vision_candidate_count",
    "ocr_candidate_count",
    "ocr_observation_count",
    "ocr_located_count",
    "ocr_provider_available_count",
    "ocr_provider_unavailable_count",
    "reason_codes",
    "summary_reason_code",
    "marker_count",
    "row_value_count",
    "column_value_count",
    "review_required",
    "corroborated_count",
    "conflicting_count",
    "ocr_only_count",
    "vision_only_count",
    "unresolved_count",
    "unavailable_count",
    "ocr_conflict_review_rate_numerator",
    "ocr_conflict_review_rate_denominator",
    "attempt",
    "attempt_number",
    "max_attempts",
    "worker_id",
    "tenant_id",
    "example_id",
    "attempt_count",
    "admission_status",
    "lease_matched",
    "retry_delay_seconds",
    "retry_exhausted",
    "error_code",
    "resource_id",
    "resource_type",
    "index_version",
    "projection_status",
)


def _safe_message(record: logging.LogRecord) -> str:
    if record.name.startswith("invoice_intelligence"):
        return record.getMessage()
    return "external_component_log"


def safe_failure_fields(error: Exception) -> dict[str, str | bool]:
    """Select only diagnostic metadata from a wrapped exception."""

    fields: dict[str, str | bool] = {}
    cause = error.__cause__
    if cause is not None:
        fields["cause_type"] = type(cause).__name__
    database_error = cause if cause is not None else error
    original = getattr(database_error, "orig", None)
    if original is not None:
        fields["db_driver_error_type"] = type(original).__name__
    invalidated = getattr(database_error, "connection_invalidated", None)
    if isinstance(invalidated, bool):
        fields["db_connection_invalidated"] = invalidated
    sqlstate = getattr(original, "sqlstate", None)
    if isinstance(sqlstate, str) and _SQLSTATE.fullmatch(sqlstate):
        fields["db_sqlstate"] = sqlstate
    return fields


class JsonFormatter(logging.Formatter):
    """Render structured application logs without external dependencies."""

    def format(self, record: logging.LogRecord) -> str:
        """Serialize a log record as one JSON object."""

        payload: dict[str, Any] = {
            "timestamp": _shanghai_timestamp(record.created),
            "level": record.levelname,
            "logger": record.name,
            "message": _safe_message(record),
        }
        for field_name in _SAFE_EXTRA_FIELDS:
            value = getattr(record, field_name, None)
            if field_name == "failure_stage" and (not isinstance(value, str) or value not in {
                "structured_response_validation", "response_artifact_retention",
                "transport", "response_decode", "schema_validation", "response_validation",
            }):
                continue
            if field_name in {"retry_exhausted", "response_contract_valid"} and (
                not isinstance(value, bool)
            ):
                continue
            if value is not None:
                payload[field_name] = value
        diagnostics = safe_schema_diagnostics(getattr(record, "schema_diagnostics", None))
        if diagnostics:
            payload["schema_diagnostics"] = diagnostics
        if getattr(record, "failure_stage", None) == "structured_response_validation":
            payload["failure_stage"] = "structured_response_validation"
            errors = getattr(record, "validation_errors", None)
            if isinstance(errors, list):
                allowed_path = {"matches", "candidate_id", "field_path", "relation",
                                "support_pattern_ids", "conflict_pattern_ids",
                                "candidate_field_paths", "unknown", "groups", "regions",
                                "page_number", "left", "top", "right", "bottom", "uncertain"}
                allowed_types = {"missing", "extra_forbidden", "literal_error", "string_type",
                                 "string_too_short", "string_too_long", "list_type", "too_long",
                                 "too_short", "int_type", "float_type", "bool_type", "dict_type",
                                 "value_error", "json_invalid", "model_type"}
                payload["validation_errors"] = [{
                    "path": [part if (type(part) is int and 0 <= part <= 1000)
                             or (isinstance(part, str) and part in allowed_path) else "unknown"
                             for part in item["path"][:8]],
                    "type": item.get("type") if item.get("type") in allowed_types else "unknown",
                } for item in errors[:8] if isinstance(item, dict)
                    and isinstance(item.get("path"), (list, tuple))
                    and isinstance(item.get("type"), str)]
        if record.exc_info and record.exc_info[0] is not None:
            payload["exception_type"] = record.exc_info[0].__name__
        try:
            from invoice_intelligence.infrastructure.observability.trace import (
                current_trace_fields,
            )

            for field_name, value in current_trace_fields().items():
                payload.setdefault(field_name, value)
        except ImportError:
            pass
        return json.dumps(payload, ensure_ascii=False, default=str)


class SafeTextFormatter(logging.Formatter):
    """Render metadata-only text logs without exception bodies or tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        context: dict[str, object] = {}
        try:
            from invoice_intelligence.infrastructure.observability.trace import (
                current_trace_fields,
            )

            context.update(current_trace_fields())
        except ImportError:
            pass
        for name in (
            "http_method", "http_route", "status_code", "duration_ms", "error_type",
            "cause_type", "db_driver_error_type", "db_connection_invalidated",
            "db_sqlstate", "validation_error_type", "validation_error_count",
            "trace_id", "tenant_id", "job_id", "document_id", "variant",
            "stage", "outcome", "attempt_count", "retry_scheduled",
            "next_attempt_at", "error_code",
        ):
            value = getattr(record, name, None)
            if value is not None:
                context.setdefault(name, value)
        fields = " ".join(f"{key}={value}" for key, value in context.items())
        suffix = f" {fields}" if fields else ""
        if record.exc_info and record.exc_info[0] is not None:
            suffix += f" exception_type={record.exc_info[0].__name__}"
        return (
            f"{_shanghai_timestamp(record.created)} "
            f"{record.levelname} "
            f"{record.name} {_safe_message(record)}{suffix}"
        )


def configure_logging(settings: Settings, *, component: str = "api") -> None:
    """Configure process logging from immutable settings."""

    formatter_name = "json" if settings.log_json else "text"
    file_enabled = (
        settings.log_file_enabled
        if settings.log_file_enabled is not None
        else settings.environment is Environment.DEVELOPMENT
    )
    handlers: dict[str, dict[str, object]] = {
        "default": {
            "class": "logging.StreamHandler",
            "formatter": formatter_name,
            "stream": "ext://sys.stdout",
        },
    }
    root_handlers = ["default"]
    if file_enabled:
        if not _COMPONENT_NAME.fullmatch(component):
            raise ValueError("Invalid logging component name")
        log_dir = settings.log_directory.expanduser().resolve() / component
        log_dir.mkdir(parents=True, exist_ok=True)
        _prune_stale_files(log_dir, component, settings.log_file_retention_days)
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "formatter": "json",
            "filename": str(log_dir / f"{component}-{os.getpid()}.jsonl"),
            "maxBytes": settings.log_file_max_bytes,
            "backupCount": settings.log_file_backup_count,
            "encoding": "utf-8",
        }
        root_handlers.append("file")
    dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "json": {"()": JsonFormatter},
                "text": {"()": SafeTextFormatter},
            },
            "handlers": handlers,
            "root": {
                "handlers": root_handlers,
                "level": settings.log_level,
            },
        }
    )
