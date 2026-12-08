"""仅用合成编号核验OCR信号边界，不调用模型、服务或数据库。"""

import argparse
import json
from pathlib import Path

from invoice_intelligence.application.services.extraction_validation import (
    EvidenceBasedExtractionValidator,
    ValidationThresholds,
)
from invoice_intelligence.domain.extraction import OCRFieldObservation
from invoice_intelligence.domain.workflow import SignalVerdict


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("artifacts/ocr-visual-priority-20261208")
    )
    args = parser.parse_args()
    cases = [
        ("R9-exact-control", "INV-000001", "INV-000001", SignalVerdict.PASSED),
        ("R9-real-digit-difference", "INV-000001", "INV-000002", SignalVerdict.FAILED),
        ("R9-separator-removed", "001-02", "00102", SignalVerdict.FAILED),
    ]
    items = []
    for case_id, visual, ocr, expected in cases:
        signal = EvidenceBasedExtractionValidator._ocr_signal(
            "invoice_number",
            visual,
            None,
            (OCRFieldObservation("invoice_number", 1, (ocr,)),),
            ValidationThresholds().ocr_match_threshold,
        )
        items.append(
            {
                "case_id": case_id,
                "expected": expected.value,
                "observed": signal.verdict.value,
                "score": signal.score,
                "passed": signal.verdict is expected,
            }
        )
    report = {
        "passed": all(item["passed"] for item in items),
        "items": items,
        "scope": "legacy OCR consistency signal only; not an end-to-end auto-pass claim",
        "external_calls": 0,
    }
    target = args.output
    target.mkdir(parents=True, exist_ok=True)
    (target / "r9-risk.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
