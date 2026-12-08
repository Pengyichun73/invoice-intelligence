"""验收参考、正式评分和恢复边界只使用合成数据。"""

import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.invoice_acceptance_core import (
    blocked_submission,
    can_recheck_preflight,
    can_reconcile_read,
    canonical_value,
    choose_pilot,
    merge_references,
    reference_summary,
    score_fields,
)


def source(kind, value, identity="source", path="invoice_number"):
    return {"id": identity, "kind": kind, "fields": {path: {"state": "present", "value": value}}}


def test_legacy_conversion_keeps_original_and_identifiers():
    raw = source("human_legacy_gold", "00012")
    raw["fields"]["attribute_2"] = {"state": "present", "value": "legacy"}
    before = copy.deepcopy(raw)
    result = merge_references([raw])
    assert "attribute_2" not in result["fields"]
    assert result["fields"]["invoice_number"]["value"] == "00012"
    assert raw == before
    assert canonical_value("bookkeeping_datetime", "2026-11-26T23:40:00+08:00") == "2026-11-26"
    assert canonical_value("invoice_total_amount", "1200.00") == canonical_value(
        "invoice_total_amount", 1200
    )


def test_conflicts_are_not_overwritten_and_ai_is_not_formal_gold():
    result = merge_references(
        [
            source("human_gold", "00012"),
            source("human_review", "00013", "other"),
            source("ai", "00012", "ai"),
        ]
    )
    assert result["fields"]["invoice_number"]["status"] == "conflict"
    assert not result["fields"]["invoice_number"]["scorable"]
    ai = merge_references([source("ai", "00012")])
    assert not ai["fields"]["invoice_number"]["scorable"]
    assert ai["fields"]["invoice_number"]["status"] == "ai_only"


def test_confirmed_incorrect_is_not_a_reference_value():
    negative = source("human_review", "00012")
    negative["label_type"] = "confirmed_incorrect"
    assert not merge_references([negative])["fields"]["invoice_number"]["scorable"]


def test_ai_diagnostic_is_separate_from_human_accuracy():
    reference = merge_references([source("ai", "synthetic")])
    result = score_fields({"invoice_number": "synthetic"}, reference, [])
    assert result["scorable_fields"] == result["correct_fields"] == 0
    assert result["ai_diagnostic_fields"] == 1
    assert result["fields"]["invoice_number"]["ai_diagnostic_correct"] is True


def test_report_has_no_values_and_unknown_is_not_counted_correct():
    references = merge_references([source("human_gold", "private-synthetic-value")])
    summary = reference_summary(references)
    assert "private-synthetic-value" not in str(summary)
    score = score_fields(
        {"invoice_number": "wrong"},
        references,
        [{"field_path": "invoice_number", "route": "accepted"}],
    )
    assert score["wrong_auto_passes"] == 1
    assert score["scorable_fields"] == 1
    assert score["correct_fields"] == 0
    assert score["unscored_fields"] == 17
    assert "wrong" not in str(score["fields"])


@pytest.mark.parametrize("state", ["submitting", "result_pending", "failed"])
def test_uncertain_or_failed_submission_never_creates_a_second_run(state):
    assert blocked_submission({"state": state, "run_id": None})
    assert not blocked_submission({"state": "planned", "run_id": None})
    assert blocked_submission({"state": state, "run_id": "known"})


def test_pilot_covers_gold_small_image_alpha_and_is_deterministic():
    cases = [
        {
            "id": str(i),
            "checksum": str(i),
            "width": 100 + i,
            "height": 100,
            "mode": "RGBA" if i == 6 else "RGB",
            "template_group": str(i % 3),
            "has_gold5": i == 3,
            "human_fields": 18 if i in {2, 3, 4} else 0,
        }
        for i in range(9)
    ]
    selected = choose_pilot(cases)
    assert len(selected) == len(set(selected)) == 5
    assert {"3", "0", "6"} <= set(selected)
    assert selected == choose_pilot(list(reversed(cases)))


def test_missing_human_value_is_not_invented_as_absent():
    result = merge_references([source("human_review", None)])
    assert not result["fields"]["invoice_number"]["scorable"]


def test_null_semantics_match_business_reference_without_hiding_strict_difference():
    reference = merge_references(
        [
            {
                "id": "human",
                "kind": "human_gold",
                "fields": {"is_seal": {"state": "absent", "value": None}},
            }
        ]
    )
    score = score_fields(
        {"is_seal": "NULL"}, reference, [{"field_path": "is_seal", "route": "accepted"}]
    )
    assert score["correct_fields"] == 0 and score["wrong_auto_passes"] == 1
    assert score["business_correct_fields"] == 1
    assert score["business_wrong_auto_passes"] == 0
    assert score["semantic_difference_fields"] == 1
    assert score["fields"]["is_seal"]["difference_kind"] == "semantic_null"
    wrong = merge_references([source("human_gold", "CN", path="is_seal")])
    assert score_fields({"is_seal": "NULL"}, wrong, [])["business_correct_fields"] == 0


def test_preflight_recheck_cannot_reset_an_existing_submission_or_failed_run():
    state = {
        "blocked": {"code": "preflight_failed"},
        "cases": [{"state": "planned", "run_id": None}],
    }
    assert can_recheck_preflight(state)
    for change in [
        {"state": "submitting"},
        {"state": "planned", "run_id": "known"},
        {"state": "blocked"},
    ]:
        altered = copy.deepcopy(state)
        altered["cases"][0].update(change)
        assert not can_recheck_preflight(altered)


def test_read_reconciliation_needs_a_known_run_and_cannot_override_misacceptance():
    state = {
        "blocked": {"sample": "case", "code": "RemoteProtocolError"},
        "cases": [{"id": "case", "run_id": "known", "state": "blocked"}],
    }
    assert can_reconcile_read(state)
    for code in ["IncorrectAutomaticAcceptance", "RuntimeChanged", "RunFailed"]:
        altered = copy.deepcopy(state)
        altered["blocked"]["code"] = code
        assert not can_reconcile_read(altered)
    state["cases"][0]["run_id"] = None
    assert not can_reconcile_read(state)


def test_read_reconciliation_cannot_clear_manual_snapshot_block():
    state = {
        "blocked": {
            "sample": "case",
            "code": "ProbeFailure",
            "error_type": "AutomaticSnapshotUnavailable",
        },
        "cases": [{"id": "case", "run_id": "known", "state": "blocked"}],
    }
    assert not can_reconcile_read(state)


def test_client_rejects_external_reads_and_governance_writes_before_auth():
    from scripts.invoice_acceptance_client import AcceptanceClient

    client = object.__new__(AcceptanceClient)
    for method, path in [
        ("GET", "https://external.invalid/api/v1/health"),
        ("POST", "/api/v1/memory/admissions/approve"),
        ("POST", "/api/v1/documents/../memory/extract"),
    ]:
        with pytest.raises(ValueError):
            client.request(method, path)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_connection_interruption_only_retries_a_read(monkeypatch, method):
    from unittest.mock import Mock

    import httpx

    from scripts.invoice_acceptance_client import AcceptanceClient

    client = object.__new__(AcceptanceClient)
    client.ensure_auth = lambda: None
    monkeypatch.setattr("scripts.invoice_acceptance_client.time.sleep", lambda _: None)
    response = httpx.Response(200, json={"status": "processing"})
    client.http = SimpleNamespace(
        request=Mock(
            side_effect=[httpx.RemoteProtocolError("synthetic connection close"), response]
        )
    )
    path = "/api/v1/runs/known" if method == "GET" else "/api/v1/documents"
    if method == "GET":
        assert client.request(method, path)[0]["status"] == "processing"
        assert client.http.request.call_count == 2
    else:
        with pytest.raises(httpx.RemoteProtocolError):
            client.request(method, path)
        assert client.http.request.call_count == 1


def test_submission_timeout_persists_block_and_resume_never_posts_again(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location(
        "invoice_trial", scripts / "run-invoice-acceptance.py"
    )
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, "APPROVED_LOCAL_REFERENCES", {})
    original = tmp_path / "synthetic.png"
    original.write_bytes(b"synthetic")
    references = merge_references([source("human_gold", "synthetic")])
    case = {
        "id": "INV-001",
        "batch": 0,
        "source": str(original),
        "checksum": runner.checksum(original),
        "state": "planned",
        "run_id": None,
        "document_id": "a" * 36,
        "human_fields": 1,
        "historical_overlap": False,
        "references": reference_summary(references),
    }
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path))
        raise TimeoutError("synthetic uncertain request")

    def probe(action, **kwargs):
        if action == "inventory":
            return {
                "documents": [],
                "sources": [dict(source("human_gold", "synthetic"), checksum=case["checksum"])],
            }
        return {"tenant_id": "tenant", "version": "frozen"}

    client = SimpleNamespace(probe=probe, request=request, account={"password": "synthetic-key"})
    state = {
        "session": "synthetic",
        "source_root": str(tmp_path),
        "tenant_id": "tenant",
        "cases": [case],
        "pins": None,
        "blocked": None,
    }
    first = runner.run_batch(tmp_path, state, client, 0)
    saved = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert first["blocked"] and saved["cases"][0]["state"] == "blocked"
    assert len(calls) == 1
    runner.run_batch(tmp_path, saved, client, 0)
    assert len(calls) == 1


def test_observe_only_finishes_known_run_without_any_write(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location(
        "invoice_observe", scripts / "run-invoice-acceptance.py"
    )
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, "APPROVED_LOCAL_REFERENCES", {})
    original = tmp_path / "synthetic.png"
    original.write_bytes(b"synthetic")
    reference = source("human_gold", "synthetic")
    case = {
        "id": "case",
        "batch": 0,
        "source": str(original),
        "checksum": runner.checksum(original),
        "state": "polling",
        "run_id": "known",
        "document_id": "document",
        "human_fields": 1,
        "historical_overlap": True,
        "references": reference_summary(merge_references([reference])),
    }
    pins = {"tenant_id": "tenant", "version": "fixed"}

    def probe(action, **kwargs):
        if action == "inventory":
            return {"documents": [], "sources": [dict(reference, checksum=case["checksum"])]}
        if action == "run":
            return {
                "invoice": {"invoice_number": "synthetic"},
                "decisions": [{"field_path": "invoice_number", "route": "accepted"}],
                "calls": {"observed_send_attempts": 1},
            }
        return pins

    methods = []

    def request(method, path, **kwargs):
        methods.append(method)
        assert method == "GET"
        return {"status": "pending_review"}, None

    client = SimpleNamespace(probe=probe, request=request)
    state = {
        "session": "synthetic",
        "source_root": str(tmp_path),
        "tenant_id": "tenant",
        "cases": [case],
        "pins": pins,
        "blocked": None,
    }
    result = runner.run_batch(tmp_path, state, client, 0, only_case="case", observe_only=True)
    assert methods == ["GET"]
    assert result["blocked"] is None
    assert case["state"] == "observed"
    assert result["correct_fields"] == 1


def load_runner(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location(
        "invoice_locked", scripts / "run-invoice-acceptance.py"
    )
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, "APPROVED_LOCAL_REFERENCES", {})
    return runner


def test_user_stopped_submission_never_queries_uploads_or_extracts(tmp_path, monkeypatch):
    runner = load_runner(monkeypatch)
    case = {
        "id": "case",
        "batch": 1,
        "state": "planned",
        "run_id": None,
        "document_id": "doc",
        "checksum": "synthetic",
        "human_fields": 0,
        "historical_overlap": False,
    }
    state = {
        "session": "synthetic",
        "cases": [case],
        "blocked": None,
        "submission_stopped": True,
        "scope_images": 5,
    }
    calls = []

    def unexpected(*args, **kwargs):
        calls.append(args)
        pytest.fail("停止后不得访问服务或创建新提取")

    result = runner.run_batch(
        tmp_path,
        state,
        SimpleNamespace(request=unexpected, probe=unexpected),
        1,
    )
    assert result["submission_stopped"] is True
    assert calls == [] and result["blocked"] is None
    assert case["state"] == "planned" and case["run_id"] is None


def test_hyphen_spacing_diagnostic_does_not_relax_strict_scoring():
    reference = merge_references([source("human_gold", "SYNTH - 05", path="voucher_number")])
    score = score_fields(
        {"voucher_number": "SYNTH-05"},
        reference,
        [{"field_path": "voucher_number", "route": "accepted"}],
    )
    assert score["correct_fields"] == 0
    assert score["wrong_auto_passes"] == 1
    assert score["fields"]["voucher_number"]["hyphen_spacing_only_difference"] is True
    other = score_fields({"voucher_number": "SYNTH-06"}, reference, [])
    assert other["fields"]["voucher_number"]["hyphen_spacing_only_difference"] is False
    assert "SYNTH" not in str(score)


@pytest.mark.parametrize("path", ["invoice_remark", "voucher_number"])
def test_approved_hyphen_spacing_counts_business_match_but_keeps_strict_difference(path):
    reference = merge_references([source("human_gold", "SYNTH - 005", path=path)])
    score = score_fields(
        {path: "SYNTH-005"}, reference, [{"field_path": path, "route": "accepted"}]
    )
    assert score["correct_fields"] == 0 and score["wrong_auto_passes"] == 1
    assert score["business_correct_fields"] == 1
    assert score["business_wrong_auto_passes"] == 0
    assert score["format_difference_fields"] == 1
    assert score["fields"][path]["difference_kind"] == "hyphen_spacing"


@pytest.mark.parametrize(
    "path,reference_value,actual",
    [
        ("voucher_number", "SYNTH - 005", "SYNTH-05"),
        ("voucher_number", "SYNTH - 005", "SYNTH005"),
        ("voucher_number", "SYNTH - 005", "SYNTH_005"),
        ("voucher_number", "SYNTH - 005", "SYNTH\n-005"),
        ("invoice_remark", "SYN TH - 005", "SYNTH-005"),
        ("invoice_unique_code", "SYNTH - 005", "SYNTH-005"),
    ],
)
def test_format_policy_cannot_hide_content_newline_or_other_field_differences(
    path, reference_value, actual
):
    reference = merge_references([source("human_gold", reference_value, path=path)])
    score = score_fields({path: actual}, reference, [{"field_path": path, "route": "accepted"}])
    assert score["business_correct_fields"] == 0
    assert score["business_wrong_auto_passes"] == 1
    assert score["format_difference_fields"] == 0


def test_format_reclassification_needs_fresh_audit_and_preserves_original_block(monkeypatch):
    runner = load_runner(monkeypatch)
    reference = merge_references([source("human_gold", "SYNTH - 005", path="voucher_number")])
    score = score_fields(
        {"voucher_number": "SYNTH-005"},
        reference,
        [{"field_path": path, "route": "accepted"} for path in reference["fields"]],
    )
    blocker = {"sample": "case", "code": "IncorrectAutomaticAcceptance"}
    state = {"blocked": blocker, "cases": [{"id": "case", "run_id": "known", "state": "blocked"}]}
    observation = {
        "id": "case",
        "run_id": "known",
        "server_status": "completed",
        "judgments": score,
    }
    for changed in [
        {"server_status": "failed"},
        {"run_id": "other"},
        {"judgments": dict(score, business_wrong_auto_passes=1)},
    ]:
        with pytest.raises(ValueError):
            runner.apply_format_policy(copy.deepcopy(state), [dict(observation, **changed)])
    runner.apply_format_policy(state, [observation])
    assert state["blocked"] is None and state["cases"][0]["state"] == "observed"
    assert state["score_policy_changes"][0]["previous_block"] == blocker
    assert state["cases"][0]["judgments"]["wrong_auto_passes"] == 1
    assert "SYNTH" not in str(state)


def test_only_explicit_approved_local_reference_is_human(tmp_path, monkeypatch):
    runner = load_runner(monkeypatch)
    approved = tmp_path / "approved.json"
    untrusted = tmp_path / "model-output.json"
    approved.write_text(json.dumps([{"file": "sample.png", "fields": {"invoice_number": "human"}}]))
    untrusted.write_text(
        json.dumps([{"file": "sample.png", "fields": {"invoice_number": "model"}}])
    )
    monkeypatch.setattr(
        runner, "APPROVED_LOCAL_REFERENCES", {"approved.json": runner.checksum(approved)}
    )
    cases = [{"id": "synthetic", "source": "sample.png", "checksum": "checksum"}]
    sources = runner.sources_for(tmp_path, cases, {"sources": []})["checksum"]
    assert len(sources) == 1 and sources[0]["fields"]["invoice_number"]["value"] == "human"
    approved.write_text("[]")
    with pytest.raises(ValueError, match="ApprovedLocalReferenceChanged"):
        runner.sources_for(tmp_path, cases, {"sources": []})


@pytest.mark.parametrize(
    "marker,value",
    [
        ("human_correction", {"fields": []}),
        ("correction_events", [{"id": "synthetic"}]),
        ("memory_recovery_id", "synthetic"),
        ("review_fact_persistence_failed", True),
    ],
)
def test_manual_checkpoint_cannot_be_scored_as_automatic(marker, value):
    from scripts.invoice_acceptance_probe import require_automatic_snapshot

    with pytest.raises(ValueError, match="AutomaticSnapshotUnavailable"):
        require_automatic_snapshot({marker: value}, None, "tenant", "known")


@pytest.mark.parametrize(
    "table", ["human_corrections", "correction_events", "memory_review_recoveries", "review_tasks"]
)
def test_durable_review_fact_blocks_scoring_before_async_examples_exist(table):
    from sqlalchemy import create_engine

    from scripts.invoice_acceptance_probe import require_automatic_snapshot

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE extraction_runs (run_id TEXT, tenant_id TEXT)")
            conn.exec_driver_sql("INSERT INTO extraction_runs VALUES ('known', 'tenant')")
            for name in ("human_corrections", "correction_events", "memory_review_recoveries"):
                conn.exec_driver_sql(f"CREATE TABLE {name} (run_id TEXT)")
            conn.exec_driver_sql(
                "CREATE TABLE review_tasks (run_id TEXT, tenant_id TEXT, "
                "status TEXT, submitted_at TEXT)"
            )
            if table == "review_tasks":
                conn.exec_driver_sql(
                    "INSERT INTO review_tasks VALUES ('known','tenant','submitted',NULL)"
                )
            else:
                conn.exec_driver_sql(f"INSERT INTO {table} VALUES ('known')")
            with pytest.raises(ValueError, match="AutomaticSnapshotUnavailable"):
                require_automatic_snapshot({}, conn, "tenant", "known")
            require_automatic_snapshot({}, conn, "other-tenant", "known")
    finally:
        engine.dispose()


def test_read_audit_preserves_blocker_and_never_submits(tmp_path, monkeypatch):
    runner = load_runner(monkeypatch)
    original = tmp_path / "synthetic.png"
    original.write_bytes(b"synthetic")
    reference = source("human_gold", "SYNTH - 05", path="voucher_number")
    case = {
        "id": "case",
        "state": "blocked",
        "run_id": "known",
        "document_id": "document",
        "source": str(original),
        "checksum": runner.checksum(original),
        "references": reference_summary(merge_references([reference])),
    }
    pins = {"tenant_id": "tenant", "version": "fixed"}
    blocker = {"sample": "case", "code": "IncorrectAutomaticAcceptance"}
    state = {
        "cases": [case],
        "tenant_id": "tenant",
        "pins": pins,
        "source_root": str(tmp_path),
        "blocked": blocker,
    }

    def probe(action, **kwargs):
        if action == "inventory":
            return {"documents": [], "sources": [dict(reference, checksum=case["checksum"])]}
        if action == "run":
            return {
                "invoice": {"voucher_number": "SYNTH-05"},
                "calls": {},
                "decisions": [{"field_path": "voucher_number", "route": "accepted"}],
            }
        return pins

    methods = []

    def request(method, path):
        methods.append(method)
        assert method == "GET"
        return {"status": "completed"}, None

    audit = runner.audit_existing(state, SimpleNamespace(probe=probe, request=request))
    assert methods == ["GET"]
    assert state["blocked"] == blocker and case["state"] == "blocked"
    assert audit[0]["judgments"]["wrong_auto_passes"] == 1
    assert "SYNTH" not in str(audit)


def test_session_lock_rejects_second_writer_and_releases_after_error(tmp_path, monkeypatch):
    runner = load_runner(monkeypatch)
    with pytest.raises(ValueError, match="synthetic"):
        with runner.session_lock(tmp_path):
            with pytest.raises(RuntimeError, match="AcceptanceAlreadyRunning"):
                with runner.session_lock(tmp_path):
                    pytest.fail("second writer acquired the lock")
            raise ValueError("synthetic")
    with runner.session_lock(tmp_path):
        pass


def test_server_duration_is_distinct_from_local_observation_time(monkeypatch):
    runner = load_runner(monkeypatch)
    assert (
        runner.server_elapsed_seconds(
            {
                "created_at": "2026-11-26T17:00:00Z",
                "updated_at": "2026-11-27T01:00:00Z",
            }
        )
        == 28800
    )
    assert runner.server_elapsed_seconds({}) is None
    assert runner.server_elapsed_seconds({"created_at": "bad", "updated_at": "bad"}) is None
    assert (
        runner.server_elapsed_seconds(
            {
                "created_at": "2026-11-27T01:00:00Z",
                "updated_at": "2026-11-26T17:00:00Z",
            }
        )
        is None
    )
