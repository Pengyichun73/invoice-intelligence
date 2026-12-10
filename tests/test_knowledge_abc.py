"""C3仅用技术引用与合成判断；禁止真实Provider、数据库和票据读取。"""

import asyncio
import copy
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from invoice_intelligence.domain.invoice import InvoiceExtraction
from scripts.knowledge_abc import (
    ABCManifest,
    CheckpointConflict,
    LocalABCCheckpoint,
    SavedJudgmentAdapter,
    build_plan,
    pending_call_plan,
    preflight,
    run_saved,
    summarize_saved,
)


def digest(value):
    return sha256(value.encode()).hexdigest()


def manifest_data():
    ref_fields = {
        path: {"state": "absent", "value_digest": digest("null")}
        for path in InvoiceExtraction.model_fields
    }
    release = {
        "object_id": "field-release",
        "checksum": digest("field-release"),
        "published_at": "2026-12-01T00:00:00Z",
        "catalog_version": "catalog-1",
        "semantic_index_version": "fields-1",
        "semantic_checksum": digest("fields"),
    }
    return {
        "contract_version": "knowledge-abc-v1",
        "experiment_id": "synthetic-exp",
        "tenant_id": "synthetic-tenant",
        "frozen_at": "2026-12-08T00:00:00Z",
        "common": {
            "schema_version": "5.0.0",
            "model_version": "synthetic-model",
            "base_prompt_version": "synthetic-prompt",
            "preprocessing_checksum": digest("prep"),
            "auxiliary_checksum": digest("aux"),
            "validation_policy_version": "synthetic-validation",
            "comparison_policy_version": "synthetic-comparison",
            "code_fingerprint": digest("source"),
            "vision_baseline_checksum": digest("vision"),
        },
        "field_release": release,
        "case_release": {
            **release,
            "object_id": "pair-release",
            "checksum": digest("pair-release"),
            "index_version": "cases-1",
            "index_checksum": digest("cases"),
        },
        "knowledge_sources": [
            {
                "source_id": "knowledge-source",
                "document_checksum": digest("knowledge-doc"),
                "origin_group": "knowledge-origin",
                "template_group": "knowledge-template",
                "supplier_group": "knowledge-supplier",
                "partition": "knowledge",
                "available_at": "2026-12-01T00:00:00Z",
            }
        ],
        "cases": [
            {
                "case_id": "case-1",
                "document_checksum": digest("eval-doc"),
                "origin_group": "eval-origin",
                "template_group": "eval-template",
                "supplier_group": "eval-supplier",
                "references": [
                    {
                        "source_id": "reference-1",
                        "source_kind": "frozen_gold",
                        "source_checksum": digest("gold"),
                        "document_checksum": digest("eval-doc"),
                        "schema_version": "5.0.0",
                        "comparison_policy_version": "synthetic-comparison",
                        "confirmed_by": "synthetic-reviewer",
                        "confirmed_at": "2026-12-02T00:00:00Z",
                        "fields": ref_fields,
                    }
                ],
            }
        ],
        "max_mode_runs": 3,
        "provider_limits": {"vision": 0, "ocr": 0, "embedding": 0, "reranker": 0, "text": 0},
    }


def saved_rows(plan):
    rows = []
    for mode in plan["modes"]:
        case = plan["cases"][0]
        rows.append(
            {
                "case_id": case["case_id"],
                "mode": mode["mode"],
                "status": "completed",
                "execution_id": f"saved-{mode['mode']}",
                "document_checksum": case["document_checksum"],
                "binding_digest": mode["binding_digest"],
                "reference_digest": case["reference_digest"],
                "fields": {
                    path: {"correct": True, "review_required": False, "auto_accepted": True}
                    for path in InvoiceExtraction.model_fields
                },
            }
        )
    return rows


def test_plan_has_only_intended_factors_and_stable_fingerprint():
    manifest = ABCManifest.model_validate(manifest_data())
    plan = build_plan(manifest)
    assert build_plan(manifest) == plan
    a, b, c = plan["modes"]
    assert a["field_release"] is None and a["case_release"] is None
    assert b["field_release"] == c["field_release"] and b["case_release"] is None
    assert c["case_release"]["index_version"] == "cases-1"
    assert a["common"] == b["common"] == c["common"]
    assert len({mode["binding_digest"] for mode in plan["modes"]}) == 3


def test_preflight_reports_manifest_qualification_but_never_claims_authority_or_business_pass():
    report = preflight(ABCManifest.model_validate(manifest_data()))
    assert report["cases"][0]["independence"] == "unseen_template_declared"
    assert len(report["cases"][0]["qualified_fields"]) == 18
    assert report["reference_authority_verified"] is False
    assert report["business_acceptance_passed"] is False


@pytest.mark.parametrize("kind", ["ai_reference", "confirmed_incorrect"])
def test_ai_or_rejected_candidate_is_not_a_correct_human_reference(kind):
    data = manifest_data()
    data["cases"][0]["references"][0]["source_kind"] = kind
    case = preflight(ABCManifest.model_validate(data))["cases"][0]
    assert case["qualified_fields"] == []


def test_conflicting_partial_and_legacy_references_are_not_silently_reconciled():
    data = manifest_data()
    ref = data["cases"][0]["references"][0]
    other = copy.deepcopy(ref)
    other.update(source_id="other", source_kind="review_corrected")
    other["fields"]["invoice_number"] = {"state": "present", "value_digest": digest("different")}
    data["cases"][0]["references"].append(other)
    case = preflight(ABCManifest.model_validate(data))["cases"][0]
    assert "invoice_number" not in case["qualified_fields"]
    assert case["field_reasons"]["invoice_number"] == "reference_conflict"
    data["cases"][0]["references"] = [ref]
    ref["schema_version"] = "4.0.0"
    assert preflight(ABCManifest.model_validate(data))["cases"][0]["qualified_fields"] == []


@pytest.mark.parametrize("fault", ["same_bytes", "rescan", "training", "future", "unknown_group"])
def test_leakage_and_missing_group_evidence_never_becomes_independent_success(fault):
    data = manifest_data()
    source = data["knowledge_sources"][0]
    case = data["cases"][0]
    if fault == "same_bytes":
        source["document_checksum"] = case["document_checksum"]
    elif fault == "rescan":
        source["origin_group"] = case["origin_group"]
    elif fault == "training":
        source.update(partition="training", origin_group=case["origin_group"])
    elif fault == "future":
        source["available_at"] = "2026-12-09T00:00:00Z"
    else:
        source["supplier_group"] = None
    report = preflight(ABCManifest.model_validate(data))
    assert report["cases"][0]["independence"] in {"historical_overlap", "blocked", "unknown"}
    assert report["business_acceptance_passed"] is False


def test_l1_complete_rows_only_produce_diagnostic_paired_counts():
    manifest = ABCManifest.model_validate(manifest_data())
    plan = build_plan(manifest)
    rows = saved_rows(plan)
    rows[0]["fields"]["invoice_number"]["correct"] = False
    report = summarize_saved(manifest, rows)
    assert report["comparable_case_count"] == 1
    assert report["diagnostic_pairs"]["A_to_B"]["helpful_fields"] == 1
    assert report["diagnostic_pairs"]["B_to_C"]["helpful_fields"] == 0
    assert report["official_scored_fields"] == 0
    assert report["external_provider_calls"] == 0


@pytest.mark.parametrize(
    "fault", ["missing", "legacy_variant", "binding", "reference", "failed", "duplicate"]
)
def test_saved_rows_missing_or_drifted_are_not_comparable_and_do_not_trigger_inference(fault):
    manifest = ABCManifest.model_validate(manifest_data())
    rows = saved_rows(build_plan(manifest))
    if fault == "missing":
        rows.pop()
    elif fault == "legacy_variant":
        rows[0]["mode"] = "vision"
    elif fault == "binding":
        rows[0]["binding_digest"] = digest("old-code")
    elif fault == "reference":
        rows[0]["reference_digest"] = digest("other-reference")
    elif fault == "failed":
        rows[0]["status"] = "failed"
    else:
        rows.append(copy.deepcopy(rows[0]))
    report = summarize_saved(manifest, rows)
    assert report["comparable_case_count"] == 0
    assert report["external_provider_calls"] == 0


@pytest.mark.asyncio
async def test_saved_runner_checkpoint_reuses_only_exact_completed_modes(tmp_path):
    manifest = ABCManifest.model_validate(manifest_data())
    adapter = SavedJudgmentAdapter(saved_rows(build_plan(manifest)))
    store = LocalABCCheckpoint(tmp_path / "checkpoint.json")
    first = await run_saved(manifest, adapter, store)
    assert first["status"] == "completed" and adapter.read_count == 3
    second = await run_saved(manifest, adapter, store)
    assert second["status"] == "completed" and adapter.read_count == 3
    changed = manifest_data()
    changed["common"]["code_fingerprint"] = digest("changed-code")
    with pytest.raises(CheckpointConflict):
        await run_saved(ABCManifest.model_validate(changed), adapter, store)
    assert adapter.read_count == 3


@pytest.mark.asyncio
async def test_changed_saved_judgments_or_tampered_checkpoint_cannot_reuse_old_success(tmp_path):
    manifest = ABCManifest.model_validate(manifest_data())
    rows = saved_rows(build_plan(manifest))
    path = tmp_path / "checkpoint.json"
    adapter = SavedJudgmentAdapter(rows)
    await run_saved(manifest, adapter, LocalABCCheckpoint(path))
    changed = copy.deepcopy(rows)
    changed[0]["fields"]["invoice_number"]["correct"] = False
    with pytest.raises(CheckpointConflict):
        await run_saved(manifest, SavedJudgmentAdapter(changed), LocalABCCheckpoint(path))
    checkpoint = json.loads(path.read_text())
    checkpoint["completed"]["case-1:A"]["fields"]["invoice_number"]["correct"] = False
    path.write_text(json.dumps(checkpoint), encoding="utf-8")
    with pytest.raises(CheckpointConflict):
        await run_saved(manifest, adapter, LocalABCCheckpoint(path))
    assert adapter.read_count == 3


@pytest.mark.asyncio
async def test_cancellation_after_completed_mode_resumes_without_duplicate_work(tmp_path):
    manifest = ABCManifest.model_validate(manifest_data())
    stop = asyncio.Event()
    adapter = SavedJudgmentAdapter(saved_rows(build_plan(manifest)))
    original = adapter.read

    async def once(*args):
        row = await original(*args)
        stop.set()
        return row

    adapter.read = once
    store = LocalABCCheckpoint(tmp_path / "checkpoint.json")
    assert (await run_saved(manifest, adapter, store, stop=stop))["status"] == "cancelled"
    adapter.read = original
    assert (await run_saved(manifest, adapter, store))["status"] == "completed"
    assert adapter.read_count == 3


@pytest.mark.asyncio
async def test_budget_exhaustion_and_leakage_block_before_next_adapter_read(tmp_path):
    data = manifest_data()
    data["max_mode_runs"] = 2
    manifest = ABCManifest.model_validate(data)
    adapter = SavedJudgmentAdapter(saved_rows(build_plan(manifest)))
    report = await run_saved(manifest, adapter, LocalABCCheckpoint(tmp_path / "budget.json"))
    assert report["status"] == "budget_exhausted" and adapter.read_count == 2
    data = manifest_data()
    data["knowledge_sources"][0].update(partition="training", origin_group="eval-origin")
    blocked = ABCManifest.model_validate(data)
    report = await run_saved(blocked, adapter, LocalABCCheckpoint(tmp_path / "blocked.json"))
    assert report["status"] == "blocked" and adapter.read_count == 2


@pytest.mark.asyncio
async def test_inflight_cancellation_remains_unknown_and_never_automatically_replays(tmp_path):
    manifest = ABCManifest.model_validate(manifest_data())
    adapter = SavedJudgmentAdapter(saved_rows(build_plan(manifest)))
    entered = asyncio.Event()

    async def blocked(*args):
        entered.set()
        await asyncio.Event().wait()

    adapter.read = blocked
    path = tmp_path / "cancelled.json"
    task = asyncio.create_task(run_saved(manifest, adapter, LocalABCCheckpoint(path)))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert json.loads(path.read_text())["pending"] is not None
    with pytest.raises(CheckpointConflict):
        await run_saved(manifest, adapter, LocalABCCheckpoint(path))


@pytest.mark.asyncio
async def test_one_checkpoint_cannot_have_two_writers(tmp_path):
    manifest = ABCManifest.model_validate(manifest_data())
    adapter = SavedJudgmentAdapter(saved_rows(build_plan(manifest)))
    entered, finish = asyncio.Event(), asyncio.Event()
    original = adapter.read

    async def blocked(*args):
        entered.set()
        await finish.wait()
        return await original(*args)

    adapter.read = blocked
    path = tmp_path / "shared.json"
    second_store = LocalABCCheckpoint(path)
    task = asyncio.create_task(run_saved(manifest, adapter, LocalABCCheckpoint(path)))
    await asyncio.wait_for(entered.wait(), 1)
    try:
        with pytest.raises(CheckpointConflict):
            await asyncio.wait_for(run_saved(manifest, adapter, second_store), 1)
    finally:
        finish.set()
        await task
    assert adapter.read_count == 3


@pytest.mark.parametrize("fault", ["no_reference", "ai_only", "unknown_judgments"])
def test_no_reference_or_no_usable_judgment_has_no_comparable_denominator(fault):
    data = manifest_data()
    if fault == "no_reference":
        data["cases"][0]["references"] = []
    elif fault == "ai_only":
        data["cases"][0]["references"][0]["source_kind"] = "ai_reference"
    manifest = ABCManifest.model_validate(data)
    rows = saved_rows(build_plan(manifest))
    if fault == "unknown_judgments":
        for row in rows:
            for field in row["fields"].values():
                field["correct"] = None
    report = summarize_saved(manifest, rows)
    assert report["comparable_case_count"] == 0
    assert report["diagnostic_pairs"]["A_to_B"]["scored_fields"] == 0


def test_old_reference_requires_explicit_conversion_and_human_identity_is_not_rewritten():
    data = manifest_data()
    source = data["cases"][0]["references"][0]
    source.update(
        schema_version="4.0.0",
        conversion_ref="explicit-conversion",
        conversion_checksum=digest("conversion"),
        converted_schema_version="5.0.0",
    )
    manifest = ABCManifest.model_validate(data)
    assert len(preflight(manifest)["cases"][0]["qualified_fields"]) == 18
    assert manifest.cases[0].references[0].confirmed_by == "synthetic-reviewer"
    assert manifest.cases[0].references[0].schema_version == "4.0.0"


@pytest.mark.parametrize("level", ["L2", "L3"])
def test_pending_call_plan_never_enables_live_execution(level):
    report = pending_call_plan(ABCManifest.model_validate(manifest_data()), level=level)
    assert report["can_execute"] is False and report["live_adapter_implemented"] is False
    assert report["external_provider_calls"] == 0
    assert report["status"] == "awaiting_authorization"
    if level == "L2":
        assert report["provider_plan"]["vision"]["send_cap"] == 0
        assert report["provider_plan"]["ocr"]["send_cap"] == 0


def cli(*args):
    script = Path(__file__).resolve().parents[1] / "scripts/evaluate_knowledge_abc.py"
    return subprocess.run(
        [sys.executable, str(script), *map(str, args)],
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def test_cli_safe_errors_output_protection_and_offline_summary(tmp_path):
    manifest = ABCManifest.model_validate(manifest_data())
    source = tmp_path / "manifest.json"
    source.write_text(manifest.model_dump_json(), encoding="utf-8")
    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps(saved_rows(build_plan(manifest))), encoding="utf-8")
    result = cli("summarize", source, "--rows", rows)
    assert result.returncode == 0, result.stdout
    assert json.loads(result.stdout)["business_acceptance_passed"] is False
    original = source.read_bytes()
    assert cli("preflight", source, "--output", source).returncode != 0
    assert source.read_bytes() == original
    source.write_text('{"private":"DO_NOT_ECHO","private":null}', encoding="utf-8")
    result = cli("preflight", source)
    assert result.returncode != 0 and "DO_NOT_ECHO" not in result.stdout + result.stderr


def test_partial_human_reference_only_qualifies_its_own_field_and_reports_source():
    data = manifest_data()
    reference = data["cases"][0]["references"][0]
    reference["fields"] = {"invoice_number": reference["fields"]["invoice_number"]}
    manifest = ABCManifest.model_validate(data)
    report = summarize_saved(manifest, saved_rows(build_plan(manifest)))
    assert report["cases"][0]["complete_reference_in_manifest"] is False
    assert report["diagnostic_pairs"]["A_to_B"]["scored_fields"] == 1
    assert report["cases"][0]["source_inventory"][0]["source_id"] == "reference-1"
    fields = report["declared_isolated_fields"]["A_to_B"]
    assert fields["invoice_number"]["scored_fields"] == 1
    assert fields["batch_code"]["scored_fields"] == 0
    assert report["official_scored_fields"] == 0


def test_supplier_overlap_is_diagnostic_only_for_both_knowledge_pairs():
    data = manifest_data()
    data["knowledge_sources"][0]["supplier_group"] = data["cases"][0]["supplier_group"]
    manifest = ABCManifest.model_validate(data)
    report = summarize_saved(manifest, saved_rows(build_plan(manifest)))
    for pair in ("A_to_B", "B_to_C"):
        assert report["diagnostic_pairs"][pair]["scored_fields"] > 0
        assert all(row["scored_fields"] == 0 for row in report["declared_isolated_fields"][pair].values())


def test_preflight_cli_nonzero_for_unusable_references_and_source_checksum_change(tmp_path):
    data = manifest_data()
    data["cases"][0]["references"][0]["document_checksum"] = digest("changed-document")
    manifest = ABCManifest.model_validate(data)
    report = preflight(manifest)
    assert report["local_summary_ready"] is False
    source = tmp_path / "manifest.json"
    source.write_text(manifest.model_dump_json(), encoding="utf-8")
    result = cli("preflight", source)
    assert result.returncode != 0
    assert json.loads(result.stdout)["business_acceptance_passed"] is False


@pytest.mark.asyncio
async def test_zero_budget_never_reads_a_saved_mode(tmp_path):
    data = manifest_data()
    data["max_mode_runs"] = 0
    manifest = ABCManifest.model_validate(data)
    adapter = SavedJudgmentAdapter(saved_rows(build_plan(manifest)))
    report = await run_saved(manifest, adapter, LocalABCCheckpoint(tmp_path / "zero.json"))
    assert report["status"] == "budget_exhausted" and adapter.read_count == 0


@pytest.mark.asyncio
async def test_checkpoint_missing_pending_marker_is_not_silently_treated_as_completed(tmp_path):
    manifest = ABCManifest.model_validate(manifest_data())
    adapter = SavedJudgmentAdapter(saved_rows(build_plan(manifest)))
    path = tmp_path / "checkpoint.json"
    await run_saved(manifest, adapter, LocalABCCheckpoint(path))
    saved = json.loads(path.read_text())
    del saved["pending"]
    path.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(CheckpointConflict):
        await run_saved(manifest, adapter, LocalABCCheckpoint(path))


@pytest.mark.asyncio
async def test_existing_null_checkpoint_is_corruption_not_a_new_experiment(tmp_path):
    manifest = ABCManifest.model_validate(manifest_data())
    adapter = SavedJudgmentAdapter(saved_rows(build_plan(manifest)))
    path = tmp_path / "checkpoint.json"
    path.write_text("null", encoding="utf-8")
    with pytest.raises(CheckpointConflict):
        await run_saved(manifest, adapter, LocalABCCheckpoint(path))
    assert adapter.read_count == 0
    assert path.read_text(encoding="utf-8") == "null"
