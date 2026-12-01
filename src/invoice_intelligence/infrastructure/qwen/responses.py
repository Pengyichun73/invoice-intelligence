"""Responses协议到现有结构化Provider响应的边界适配。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel


def responses_input(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role not in {"system", "developer", "user", "assistant"}:
            raise ValueError("Unsupported Responses message role")
        content = message.get("content")
        if isinstance(content, str):
            result.append({"role": role, "content": content})
            continue
        if not isinstance(content, (list, tuple)):
            raise ValueError("Unsupported Responses message content")
        parts: list[dict[str, Any]] = []
        for part in content:
            if not isinstance(part, Mapping):
                raise ValueError("Invalid Responses input part")
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                parts.append({"type": "input_text", "text": part["text"]})
            elif part.get("type") == "image_url" and isinstance(part.get("image_url"), Mapping):
                image = part["image_url"]
                if not isinstance(image.get("url"), str):
                    raise ValueError("Invalid Responses image reference")
                parts.append({
                    "type": "input_image", "image_url": image["url"],
                    "detail": image.get("detail", "auto"),
                })
            else:
                raise ValueError("Unsupported Responses input part")
        result.append({"role": role, "content": parts})
    return result


@dataclass(frozen=True)
class CompatibleMessage:
    content: str
    parsed: BaseModel | None


@dataclass(frozen=True)
class CompatibleChoice:
    message: CompatibleMessage
    finish_reason: str = "stop"


@dataclass(frozen=True)
class CompatibleCompletion:
    id: str
    choices: tuple[CompatibleChoice, ...]
    usage: object


def compatible_completion(response: Any) -> CompatibleCompletion:
    if response.status != "completed":
        raise ValueError("Responses output is incomplete")
    for item in response.output:
        if item.type == "message" and any(
            part.type == "refusal" for part in item.content
        ):
            raise ValueError("Responses output was refused")
    text = response.output_text
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Responses output has no structured content")
    return CompatibleCompletion(
        id=response.id,
        choices=(CompatibleChoice(CompatibleMessage(
            text, getattr(response, "output_parsed", None),
        )),),
        usage=response.usage,
    )
