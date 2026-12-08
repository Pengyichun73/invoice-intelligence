import importlib.util
from pathlib import Path

import pytest


def load_script():
    path = Path(__file__).resolve().parents[1] / "scripts/execute-catalog-publication-step.py"
    spec = importlib.util.spec_from_file_location("publication_execution", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_report_omits_source_items_and_business_values():
    result = load_script().summarize({
        "publication_id": "synthetic", "status": "case_index_pending",
        "snapshot": {"secret": "not-for-report"},
        "stages": {"case_prepare": {"index_version": "synthetic-index", "source_report": {
            "eligible_count": 1, "excluded_count": 2,
            "items": [{"business_value": "not-for-report"}],
        }}},
        "validation": {"status": "running", "raw_response": "not-for-report"},
    })
    assert "not-for-report" not in str(result)
    assert result["stages"]["case_prepare"]["source_report"]["eligible_count"] == 1
    assert result["validation"]["status"] == "running"


def test_existing_report_does_not_execute_again(tmp_path, monkeypatch, capsys):
    module = load_script()
    report = tmp_path / "execution.json"
    report.write_text('{"status":"request_reserved"}', encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["execute", "synthetic", "cost-confirmation",
                                    "--authorized-cost", "--report", str(report)])
    monkeypatch.setattr(module.httpx, "Client", lambda **kw: (_ for _ in ()).throw(
        AssertionError("Existing identity must not send requests")))
    assert module.main() == 0
    assert "request_reserved" in capsys.readouterr().out


@pytest.mark.parametrize("timeout", ["0", "-1", "29", "7201", "inf", "nan", "bad"])
def test_invalid_wait_rejected_before_report_or_request(tmp_path, monkeypatch, timeout):
    module = load_script()
    report = tmp_path / "execution.json"
    monkeypatch.setattr("sys.argv", ["execute", "synthetic", "activate",
                                    "--timeout-seconds", timeout, "--report", str(report)])
    monkeypatch.setattr(module.httpx, "Client", lambda **kw: (_ for _ in ()).throw(
        AssertionError("Invalid wait must not send requests")))
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert not report.exists()
