"""Bounded, non-authoritative semantic suggestions for observed field labels."""

from dataclasses import dataclass
from typing import Literal, Protocol


@dataclass(frozen=True, slots=True)
class FieldLabelOption:
    field_path: str
    display_name: str
    description: str
    approved_aliases: tuple[str, ...]
    negative_aliases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FieldLabelMatchSuggestion:
    relation: Literal["equivalent", "ambiguous", "unrelated"]
    candidate_field_paths: tuple[str, ...]
    model_version: str
    prompt_version: str


class FieldLabelMatchingProvider(Protocol):
    async def suggest(
        self,
        *,
        observed_label: str,
        page_number: int,
        bounding_box: tuple[int, int, int, int] | None,
        observed_value_type: str | None,
        context_labels: tuple[str, ...],
        options: tuple[FieldLabelOption, ...],
    ) -> FieldLabelMatchSuggestion: ...
