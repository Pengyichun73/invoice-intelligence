"""可信Worker租约的会话作用域；不进入业务Entity或公开请求。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from invoice_intelligence.application.ports.extraction_queue import ExtractionWorkLease

_lease: ContextVar[ExtractionWorkLease | None] = ContextVar("extraction_work_lease", default=None)


def current_extraction_lease() -> ExtractionWorkLease | None:
    return _lease.get()


@contextmanager
def extraction_lease_scope(lease: ExtractionWorkLease) -> Iterator[None]:
    token = _lease.set(lease)
    try:
        yield
    finally:
        _lease.reset(token)
