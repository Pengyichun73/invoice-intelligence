"""辅助OCR的只读就绪状态，不作为业务前置条件。"""

from invoice_intelligence.application.ports.validation import OCRReadinessProbe


async def optional_ocr_available(probe: OCRReadinessProbe | None) -> bool:
    if probe is None:
        return False
    try:
        return bool(await probe.check_ready())
    except Exception:
        return False
