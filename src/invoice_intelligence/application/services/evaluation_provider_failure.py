"""评估期间不可恢复的模型故障传播策略。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from invoice_intelligence.application.errors import (
    RemoteInferenceRequestError,
    ResourceConflictError,
    VisionExtractionError,
)
from invoice_intelligence.application.vision_failure_codes import (
    is_permanent_vision_failure,
    is_vision_contract_failure,
)

_FAIL_FAST: ContextVar[bool] = ContextVar("evaluation_provider_fail_fast", default=False)
_CACHE: ContextVar[dict[tuple[object, ...], Any] | None] = ContextVar(
    "evaluation_exact_input_cache", default=None
)
_MAX_CACHE_ENTRIES = 512


@contextmanager
def fail_fast_provider_access() -> Iterator[None]:
    token = _FAIL_FAST.set(True)
    cache_token = _CACHE.set({})
    try:
        yield
    finally:
        _CACHE.reset(cache_token)
        _FAIL_FAST.reset(token)


def is_permanent_provider_failure(error: BaseException) -> bool:
    """仅依据标准状态码或 Application 错误类型判断，不依赖模型 SDK。"""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, VisionExtractionError) and is_permanent_vision_failure(
            current.reason_code
        ):
            return True
        if isinstance(current, (PermissionError, RemoteInferenceRequestError)):
            return True
        if getattr(current, "status_code", None) in (401, 403):
            return True
        current = current.__cause__ or current.__context__
    return False


def is_vision_response_contract_failure(error: BaseException) -> bool:
    """穿透异常包装识别视觉契约失败，异常环按对象身份截断。"""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, VisionExtractionError) and is_vision_contract_failure(
            current.reason_code
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def should_abort_evaluation(error: BaseException) -> bool:
    if isinstance(error, ResourceConflictError):
        return True
    return _FAIL_FAST.get() and is_permanent_provider_failure(error)


def cached_evaluation_value(key: tuple[object, ...]) -> tuple[bool, Any]:
    cache = _CACHE.get()
    if cache is None or key not in cache:
        return False, None
    return True, cache[key]


def remember_evaluation_value(key: tuple[object, ...], value: Any) -> None:
    cache = _CACHE.get()
    if cache is not None and len(cache) < _MAX_CACHE_ENTRIES:
        cache[key] = value
