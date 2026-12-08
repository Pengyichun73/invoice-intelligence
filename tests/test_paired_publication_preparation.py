"""发布准备报告必须满足已有投影快照契约。"""

import importlib.util
import json
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "paired_preparation", Path(__file__).resolve().parents[1] / "scripts/publish-paired-index.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_eligible_member_preserves_projection_snapshot_pins():
    example = SimpleNamespace(run_id="run-synthetic", field_path="po_number", fingerprint="fp")
    admission = SimpleNamespace(status=SimpleNamespace(value="approved"), revision=7)
    payload = {"label": "synthetic-label", "scope": "synthetic-source"}
    pattern = SimpleNamespace(payload=lambda: payload)
    item = module.source_report_item("example", example, admission, pattern, [])
    assert item["example_fingerprint"] == example.fingerprint
    assert item["admission_revision"] == admission.revision
    assert (
        item["pattern_checksum"] == sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    )
    assert item["status"] == "eligible"


@pytest.mark.parametrize("status", [None, "pending", "suspended", "invalidated"])
def test_unapproved_or_missing_admission_cannot_become_a_member(status):
    admission = (
        SimpleNamespace(status=SimpleNamespace(value=status), revision=1) if status else None
    )
    with pytest.raises(RuntimeError):
        module.source_report_item("example", SimpleNamespace(), admission, object(), [])


def test_missing_source_remains_explicitly_excluded():
    item = module.source_report_item(
        "missing", None, None, None, ["source.member_no_longer_eligible"]
    )
    assert item["status"] == "excluded"
    assert item["pattern_checksum"] is None
    assert item["reason_codes"] == ["source.member_no_longer_eligible"]
