"""视觉错误码的只读兼容分类，不授予重试或恢复资格。"""

import re

VISION_RESPONSE_CONTRACT_INVALID = "vision.response.contract_invalid"
VISION_INPUT_PAYLOAD_POLICY = "vision.input.payload_policy"

_LEGACY_CODES = {
    f"vision.{provider}.{legacy}": canonical
    for provider in ("qwen", "openai")
    for legacy, canonical in {
        "schema_retry_exhausted": VISION_RESPONSE_CONTRACT_INVALID,
        "payload_policy": VISION_INPUT_PAYLOAD_POLICY,
        "access_denied": "vision.remote.access_denied",
        "request_rejected": "vision.remote.request_rejected",
        "unavailable": "vision.remote.unavailable",
        "remote_error": "vision.remote.error",
        "circuit_open": "vision.remote.circuit_open",
        "request_budget_exhausted": "vision.remote.request_budget_exhausted",
    }.items()
}


def canonical_vision_failure_code(reason_code: str) -> str:
    """仅映射已知旧码；未知错误原样保留，不根据前缀猜测语义。"""
    return _LEGACY_CODES.get(reason_code, reason_code)


def is_vision_contract_failure(reason_code: str) -> bool:
    return canonical_vision_failure_code(reason_code) == VISION_RESPONSE_CONTRACT_INVALID


def saved_vision_failure_details(message: object) -> dict[str, str]:
    """只从保存信息提取已登记错误码，不将异常正文带入响应。"""
    if not isinstance(message, str):
        return {}
    known = set(_LEGACY_CODES.values())
    for code in re.findall(r"\bvision\.[a-z_]+\.[a-z_]+\b", message[:8192]):
        canonical = canonical_vision_failure_code(code)
        if canonical in known:
            return {
                "provider_failure_code": canonical,
                **({"legacy_failure_code": code} if canonical != code else {}),
            }
    return {}


def is_permanent_vision_failure(reason_code: str) -> bool:
    return canonical_vision_failure_code(reason_code) in {
        VISION_RESPONSE_CONTRACT_INVALID,
        VISION_INPUT_PAYLOAD_POLICY,
        "vision.remote.access_denied",
        "vision.remote.request_rejected",
        "vision.remote.request_budget_exhausted",
    }
