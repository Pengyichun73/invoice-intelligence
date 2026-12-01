"""本地 OCR 结构诊断；不调用 Vision，不保存原始业务值，不修改运行事实。"""

import argparse
import asyncio
import json
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from invoice_intelligence.application.services.current_layout import amount_column, header_kind
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.domain.document import DocumentProcessingLimits, UploadDocument
from invoice_intelligence.infrastructure.documents.processor import PillowMuPdfDocumentProcessor
from invoice_intelligence.infrastructure.ocr.paddlex_http import PaddleXOCRHttpAdapter


async def diagnose(args):
    if urlsplit(args.ocr_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Only local OCR is allowed")
    output = Path(args.output)
    if output.exists():
        raise ValueError("Diagnostic output already exists")
    settings = get_settings()
    limits = DocumentProcessingLimits(
        max_upload_bytes=settings.max_upload_bytes, max_pdf_pages=settings.max_pdf_pages,
        pdf_render_dpi=settings.pdf_render_dpi, max_image_dimension=settings.max_image_dimension,
        max_image_pixels=settings.max_image_pixels,
        max_total_rendered_pixels=settings.max_total_rendered_pixels,
        image_preprocessing_enabled=settings.image_preprocessing_enabled,
        image_preprocessing_contrast=settings.image_preprocessing_contrast,
        image_preprocessing_sharpness=settings.image_preprocessing_sharpness,
    )
    processor = PillowMuPdfDocumentProcessor()
    provider = PaddleXOCRHttpAdapter(
        base_url=args.ocr_url, endpoint_path=settings.ocr_endpoint_path, max_retries=0,
        read_timeout_seconds=60,
    )
    documents = []
    try:
        for filename in args.images:
            path = Path(filename)
            if path.stat().st_size > limits.max_upload_bytes:
                raise ValueError("Diagnostic input exceeds size limit")
            content = path.read_bytes()
            inspected = await processor.inspect(
                UploadDocument(path.name, "image/png", content), limits,
            )
            images = await processor.to_vision_images(content, inspected, limits)
            result = await provider.observe_raw(images)
            columns = []
            for item in result.observations:
                kind = header_kind(item)
                if kind not in {"amount", "tax", "total"}:
                    continue
                column = amount_column(item, result.observations)
                columns.append({
                    "kind": kind, "page": item.page_number, "label_box": item.bounding_box,
                    "column_verified": column is not None,
                    "summary_rows": column.summary_rows if column else None,
                    "candidate_boxes": [value.bounding_box for value in column.candidates]
                    if column else [],
                })
            documents.append({
                "checksum": sha256(content).hexdigest(), "ocr_status": result.status.value,
                "observation_count": len(result.observations), "columns": columns,
                "anomalies": list(result.anomalies),
            })
    finally:
        await provider.aclose()
    report = {"diagnostic_only": True, "paid_model_sends": 0, "documents": documents}
    with output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=True, indent=2)
    print(json.dumps(report, ensure_ascii=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ocr-url", default="http://127.0.0.1:8277")
    parser.add_argument("--output", required=True)
    parser.add_argument("images", nargs="+", choices=None)
    asyncio.run(diagnose(parser.parse_args()))
