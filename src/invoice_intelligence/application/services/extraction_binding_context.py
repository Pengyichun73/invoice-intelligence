"""当前可信执行上下文，不接受图片或客户端提供版本。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.domain.json_types import JsonValue

_binding: ContextVar[dict[str, JsonValue] | None] = ContextVar(
    "isolated_extraction_binding", default=None,
)

SUPPORTED_PINNED_VISION_PROMPTS = frozenset({
    "invoice-vision-extraction-v4-date-only",
    "invoice-vision-extraction-v5-evidence-keys",
})


def pinned_release_runtime_supported(published: object, current: object) -> bool:
    """判断是否能执行原签发契约，不授予新契约验收资格。"""
    if not isinstance(published, dict) or not isinstance(current, dict):
        return False
    if published.get("vision_prompt") == current.get("vision_prompt"):
        return released_runtime_versions_compatible(published, current)
    if (published.get("vision_prompt") not in SUPPORTED_PINNED_VISION_PROMPTS
            or current.get("vision_prompt") not in SUPPORTED_PINNED_VISION_PROMPTS):
        return False
    return released_runtime_versions_compatible(
        published, {**current, "vision_prompt": published["vision_prompt"]},
    )


def bound_vision_prompt_version(default: str) -> str:
    """只读取服务端已核验并固定的执行绑定，不读取模型或客户端参数。"""
    snapshot = _binding.get()
    if snapshot is None or snapshot.get("purpose") not in {
        "released_memory", "accuracy_validation",
    }:
        return default
    runtime = snapshot.get("runtime_versions")
    version = runtime.get("vision_prompt") if isinstance(runtime, dict) else None
    if not isinstance(version, str) or version not in SUPPORTED_PINNED_VISION_PROMPTS:
        raise ResourceConflictError("Pinned vision prompt unavailable")
    return version

_RELEASE_RUNTIME_MODEL_KEYS = frozenset({"vision_model", "matching_model"})
MODEL_ALIAS_POLICY_VERSION = "qwen-flash-snapshot-substitution-v1"
_APPROVED_MODEL_ALIASES = frozenset({"qwen3.7-flash", "qwen3.7-flash-2026-07-15"})


def model_alias_runtime_versions_compatible(published: object, current: object) -> bool:
    """仅允许明确授权的模型端点替代，不推断其他型号或版本等价。"""
    if not isinstance(published, dict) or not isinstance(current, dict):
        return False
    if published.keys() != current.keys():
        return False
    return all(
        value == current[key]
        or key in _RELEASE_RUNTIME_MODEL_KEYS
        and isinstance(value, str) and isinstance(current[key], str)
        and value in _APPROVED_MODEL_ALIASES and current[key] in _APPROVED_MODEL_ALIASES
        for key, value in published.items()
    )


def released_runtime_versions_compatible(
    published: dict[str, str], current: dict[str, str],
) -> bool:
    """允许模型替换复用已发布索引，仍严格锁定其余运行时契约。"""

    if published == current:
        return True
    if not isinstance(published, dict) or not isinstance(current, dict):
        return False
    published_fixed = {
        key: value for key, value in published.items()
        if key not in _RELEASE_RUNTIME_MODEL_KEYS
    }
    current_fixed = {
        key: value for key, value in current.items()
        if key not in _RELEASE_RUNTIME_MODEL_KEYS
    }
    return published_fixed == current_fixed and all(
        isinstance(published.get(key), str) and isinstance(current.get(key), str)
        for key in _RELEASE_RUNTIME_MODEL_KEYS
    )


def current_isolated_binding(tenant_id: str) -> dict[str, JsonValue] | None:
    snapshot = _binding.get()
    if snapshot is not None and snapshot.get("tenant_id") != tenant_id:
        raise ResourceConflictError("Isolated extraction tenant mismatch")
    return snapshot


@contextmanager
def isolated_binding_scope(snapshot: dict[str, JsonValue] | None) -> Iterator[None]:
    token = _binding.set(snapshot)
    try:
        yield
    finally:
        _binding.reset(token)
