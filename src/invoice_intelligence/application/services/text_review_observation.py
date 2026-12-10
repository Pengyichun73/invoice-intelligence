"""仅在当前 Workflow 节点保存文本复核实际经过的分支。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(slots=True)
class TextReviewObservation:
    outcome: str | None = None


_current: ContextVar[TextReviewObservation | None] = ContextVar("text_review_record", default=None)


@contextmanager
def observe_text_review() -> Iterator[TextReviewObservation]:
    record = TextReviewObservation()
    token = _current.set(record)
    try:
        yield record
    finally:
        _current.reset(token)


def note_text_review(outcome: str) -> None:
    record = _current.get()
    if record is not None:
        record.outcome = outcome
