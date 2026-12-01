"""Value-blind invoice boundary detection boundary."""

from typing import Protocol

from invoice_intelligence.domain.document import VisionImage
from invoice_intelligence.domain.invoice_batch import InvoiceGroup


class InvoiceBoundaryProposalError(ValueError):
    """模型返回不可用边界，必须人工确认，不能重复请求。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class InvoiceSegmentationProvider(Protocol):
    async def detect(
        self, images: tuple[VisionImage, ...]
    ) -> tuple[tuple[InvoiceGroup, ...], bool]:
        """Return proposed invoice groups and whether boundaries need confirmation."""
