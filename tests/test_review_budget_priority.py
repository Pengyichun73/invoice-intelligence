"""文本复核预算优先级与精确边界；仅使用合成数据和 Mock。"""

from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from invoice_intelligence.application.ports.current_evidence_review import (
    CurrentEvidenceBatchResult,
)
from invoice_intelligence.application.ports.field_label_matching import (
    FieldPatternMatchCandidate,
    FieldPatternMatchOption,
)
from invoice_intelligence.application.services import text_review_batch as budget
from invoice_intelligence.application.services.semantic_text_review import expression_map
from invoice_intelligence.infrastructure.qwen.field_label_matching import (
    QwenFieldLabelMatchingProvider,
)
from tests.test_field_pattern_matching import fixture
from tests.test_text_review_v2 import candidates, responses, schema, summaries


def pattern_group(path, *, count=1, pattern_count=1, offset=0, label="synthetic"):
    pattern = replace(fixture()[3].verified_correct_examples[0].field_pattern, field_path=path)
    cs = tuple(
        FieldPatternMatchCandidate(
            f"c{index + offset:02d}", path, label, (), pattern.value_shape,
            "adjacent", (), (), score=1.0,
        )
        for index in range(count)
    )
    ps = tuple(
        FieldPatternMatchOption(
            f"p{index + offset:02d}",
            "confirmed_correct" if index == 0 else "confirmed_incorrect", pattern,
        )
        for index in range(pattern_count)
    )
    identities = {c.candidate_id: ("pattern", path, index + offset) for index, c in enumerate(cs)}
    return cs, ps, identities


def prepare(reviews=(), groups=(), *, semantic=False, summary=None):
    cs = tuple(c for group in groups for c in group[0])
    ps = tuple(p for group in groups for p in group[1])
    identities = {key: value for group in groups for key, value in group[2].items()}
    return budget.prepare_batch(
        cs, ps, reviews, schema(), summary if summary is not None else summaries(), identities,
        semantic_enabled=semantic,
    )


@pytest.mark.parametrize("semantic", [False, True])
@pytest.mark.parametrize("overflow", ["candidates", "characters"])
def test_history_cannot_evict_current_evidence(semantic, overflow):
    reviews = candidates(count=2)
    group = pattern_group(
        "invoice_number", count=65 if overflow == "candidates" else 1,
        label="x" * 32_000 if overflow == "characters" else "synthetic",
    )
    batch = prepare(reviews, (group,), semantic=semantic)
    assert batch.review_candidates == reviews
    assert not batch.patterns and not batch.candidates
    summary = next(s for s in batch.field_summary if s.field_path == "invoice_number")
    assert summary.candidate_ids == ("r00", "r01")
    assert len(budget.encode_payload(batch.payload)) <= 32_000


@pytest.mark.parametrize("priority", ["source", "score", "margin", "schema"])
def test_current_group_ranking_ignores_history_and_blockers(monkeypatch, priority):
    monkeypatch.setattr(budget, "MAX_CANDIDATES", 1)
    first, second = (candidates("invoice_number")[0], candidates("po_number", offset=1)[0])
    first = replace(first, score=0.5, margin=0.1, blockers=("blocked",))
    second = replace(second, score=0.5, margin=0.1, blockers=())
    if priority == "source":
        first = replace(first, source_qualified=True, score=0.1, margin=0.0)
        second = replace(second, score=1.0, margin=1.0)
    elif priority == "score":
        first = replace(first, score=0.6, margin=0.0)
    elif priority == "margin":
        first = replace(first, margin=0.2)
    batch = prepare(
        (second, first), (pattern_group("po_number"),), summary=tuple(reversed(summaries())),
    )
    assert batch.review_candidates == (first,)
    assert not batch.patterns and not batch.candidates


def test_source_priority_keeps_entire_mixed_qualification_group(monkeypatch):
    monkeypatch.setattr(budget, "MAX_CANDIDATES", 2)
    reviews = candidates(count=2)
    reviews = (replace(reviews[0], source_qualified=True, score=0.1), reviews[1])
    other = replace(candidates("po_number", offset=2)[0], score=1.0)
    batch = prepare((other, *reviews))
    assert batch.review_candidates == reviews
    assert next(s for s in batch.field_summary if s.field_path == "po_number").coverage_status == (
        "budget_excluded"
    )


@pytest.mark.parametrize("overflow", ["candidates", "characters", "patterns"])
def test_failed_pattern_group_releases_all_budget_for_next_group(overflow):
    large = pattern_group(
        "invoice_number", count=65 if overflow == "candidates" else 1,
        pattern_count=13 if overflow == "patterns" else 1,
        label="x" * 32_000 if overflow == "characters" else "synthetic",
    )
    small = pattern_group("po_number", offset=70)
    batch = prepare(groups=(large, small))
    assert batch.candidates == small[0]
    assert batch.patterns == small[1]
    assert len(budget.encode_payload(batch.payload)) <= 32_000


def test_pattern_limit_never_slices_positive_and_negative_field_group():
    first = pattern_group("invoice_number", pattern_count=11)
    second = pattern_group("po_number", pattern_count=2, offset=11)
    batch = prepare(groups=(first, second))
    assert batch.patterns == first[1]
    assert batch.candidates == first[0]
    assert any(p.label_type == "confirmed_incorrect" for p in batch.patterns)


def test_current_excluded_group_cannot_reappear_as_unique_pattern_candidate():
    reviews = candidates(count=65)
    group = pattern_group("invoice_number")
    batch = prepare(reviews, (group,), semantic=True)
    assert not batch.review_candidates and not batch.candidates and not batch.patterns
    summary = next(s for s in batch.field_summary if s.field_path == "invoice_number")
    assert summary.coverage_status == "budget_excluded" and not summary.candidate_ids
    assert batch.payload["expressions"] == []
    assert len(reviews) == 65


def test_shared_current_pattern_identity_is_counted_once(monkeypatch):
    monkeypatch.setattr(budget, "MAX_CANDIDATES", 1)
    reviews = candidates()
    c = reviews[0]
    group = pattern_group(c.field_path)
    group[2][group[0][0].candidate_id] = (
        c.evidence_id, c.field_path, c.source_scope, c.value_box, c.current_value,
    )
    batch = prepare(reviews, (group,))
    assert batch.review_candidates == reviews
    assert batch.candidates == group[0] and batch.patterns == group[1]


@pytest.mark.parametrize("semantic", [False, True])
def test_exact_32000_character_boundary_preserves_or_excludes_whole_group(semantic):
    reviews = tuple(replace(c, source_qualified=True) for c in candidates(count=2))
    initial = prepare(reviews, semantic=semantic)
    remaining = 32_000 - len(budget.encode_payload(initial.payload))
    boundary = (replace(reviews[0], label=reviews[0].label + "中" * remaining), reviews[1])
    batch = prepare(boundary, semantic=semantic)
    assert batch.review_candidates == boundary
    assert len(budget.encode_payload(batch.payload)) == 32_000
    if semantic:
        assert batch.payload["contract"] == "current-evidence-review-v3"
        assert batch.payload["policy"] == budget.SEMANTIC_POLICY_VERSION
        assert {e["reference"] for e in batch.payload["expressions"]} == set(
            expression_map(boundary)
        )
    over = (replace(boundary[0], label=boundary[0].label + "x"), boundary[1])
    excluded = prepare(over, semantic=semantic)
    assert not excluded.review_candidates
    summary = next(s for s in excluded.field_summary if s.field_path == "invoice_number")
    assert summary.coverage_status == (
        "budget_excluded"
    )
    assert len(excluded.field_summary) == 18


def test_orphan_pattern_candidates_never_consume_current_budget():
    reviews = candidates(count=2)
    group = pattern_group("invoice_number", count=65)
    batch = prepare(reviews, ((group[0], (), group[2]),))
    assert batch.review_candidates == reviews
    assert not batch.candidates and not batch.patterns


def test_actual_candidate_and_pattern_limits():
    group = pattern_group("invoice_number", count=64, pattern_count=12)
    batch = prepare(groups=(group,))
    assert len(batch.candidates) == 64
    assert len(batch.patterns) == 12
    assert len(batch.field_summary) == 18
    assert len(budget.encode_payload(batch.payload)) <= 32_000
    assert (budget.MAX_CANDIDATES, budget.MAX_PATTERNS, budget.MAX_PAYLOAD_CHARS) == (
        64, 12, 32_000,
    )


@pytest.mark.parametrize("semantic", [False, True])
def test_pattern_character_overflow_keeps_current_and_tries_later_group(semantic):
    reviews = candidates(count=2)
    first = pattern_group("invoice_number")
    initial = prepare(reviews, (first,), semantic=semantic)
    remaining = 32_000 - len(budget.encode_payload(initial.payload))
    boundary = (
        (replace(first[0][0], observed_label=first[0][0].observed_label + "x" * remaining),),
        first[1], first[2],
    )
    exact = prepare(reviews, (boundary,), semantic=semantic)
    assert exact.review_candidates == reviews
    assert exact.candidates == boundary[0]
    assert len(budget.encode_payload(exact.payload)) == 32_000
    over = (
        (replace(boundary[0][0], observed_label=boundary[0][0].observed_label + "x"),),
        boundary[1], boundary[2],
    )
    later = pattern_group("po_number", offset=1)
    batch = prepare(reviews, (over, later), semantic=semantic)
    assert batch.review_candidates == reviews
    assert batch.candidates == later[0] and batch.patterns == later[1]
    assert len(budget.encode_payload(batch.payload)) <= 32_000


def test_diagnostics_default_and_counts_do_not_change_model_payload():
    reviews = candidates(count=2)
    group = pattern_group("invoice_number", pattern_count=2)
    c = reviews[0]
    group[2][group[0][0].candidate_id] = (
        c.evidence_id, c.field_path, c.source_scope, c.value_box, c.current_value,
    )
    batch = prepare((*reviews, reviews[0]), (group,))
    field = next(d for d in batch.budget_diagnostics if d.field_path == "invoice_number")
    assert (
        field.current_group_size, field.pattern_candidate_group_size, field.pattern_group_size,
    ) == (2, 1, 2)
    assert (
        field.current_sent_count, field.pattern_candidate_sent_count, field.pattern_sent_count,
    ) == (2, 1, 2)
    assert field.unique_candidate_count == field.sent_unique_candidate_count == 2
    assert not field.current_exclusions and not field.pattern_exclusions
    total = batch.budget_diagnostics[-1]
    assert total.field_path is None
    assert total.payload_chars == len(budget.encode_payload(batch.payload))
    assert total.sent_unique_candidate_count == 2
    assert len(batch.budget_diagnostics) == 19
    assert batch.payload == budget.review_payload(
        batch.candidates, batch.patterns, batch.review_candidates, schema(), batch.field_summary,
    )
    assert "budget_diagnostics" not in batch.payload
    assert "current_value" not in asdict(field)
    legacy = budget.PreparedReviewBatch(
        batch.candidates, batch.patterns, batch.review_candidates,
        batch.field_summary, batch.payload,
    )
    assert legacy.budget_diagnostics == ()


@pytest.mark.parametrize("reason", ["candidate_limit", "payload_limit", "pattern_limit"])
def test_diagnostics_record_pattern_budget_failures_without_evicting_current(reason):
    group = pattern_group(
        "invoice_number", count=65 if reason == "candidate_limit" else 1,
        pattern_count=13 if reason == "pattern_limit" else 1,
        label="x" * 32_000 if reason == "payload_limit" else "synthetic",
    )
    batch = prepare(candidates(count=2), (group,))
    field = next(d for d in batch.budget_diagnostics if d.field_path == "invoice_number")
    assert reason in field.pattern_exclusions
    assert not field.current_exclusions
    assert field.current_sent_count == 2
    assert field.pattern_candidate_sent_count == field.pattern_sent_count == 0
    assert reason in batch.budget_diagnostics[-1].pattern_exclusions


@pytest.mark.parametrize("reason", ["candidate_limit", "payload_limit"])
def test_diagnostics_record_current_budget_failures_and_block_pattern_fallback(reason):
    reviews = candidates(count=65 if reason == "candidate_limit" else 2)
    if reason == "payload_limit":
        reviews = (replace(reviews[0], label="x" * 32_000), *reviews[1:])
    batch = prepare(reviews, (pattern_group("invoice_number"),))
    field = next(d for d in batch.budget_diagnostics if d.field_path == "invoice_number")
    assert reason in field.current_exclusions
    assert field.pattern_exclusions == ("current_group_excluded",)
    assert field.current_group_size == len(reviews)
    assert field.current_sent_count == field.sent_unique_candidate_count == 0


def test_diagnostics_report_all_simultaneous_limits_and_final_counts():
    group = pattern_group("invoice_number", count=65, pattern_count=13, label="x" * 512)
    batch = prepare(groups=(group,))
    total = batch.budget_diagnostics[-1]
    assert set(total.pattern_exclusions) == {"candidate_limit", "payload_limit", "pattern_limit"}
    assert total.pattern_candidate_group_size == total.unique_candidate_count == 65
    assert total.pattern_group_size == 13
    assert total.sent_unique_candidate_count == total.pattern_sent_count == 0
    assert total.payload_chars == len(budget.encode_payload(batch.payload)) <= 32_000


@pytest.mark.parametrize("semantic", [False, True])
def test_provider_identity_includes_exact_payload_budget_policy(semantic):
    provider = QwenFieldLabelMatchingProvider(
        client=SimpleNamespace(), payload_guard=SimpleNamespace(),
        model="synthetic", prompt_version="synthetic", semantic_review_enabled=semantic,
    )
    batch = prepare(semantic=semantic)
    assert provider.policy_identity == f"synthetic:synthetic:{batch.payload['policy']}"


@pytest.mark.asyncio
async def test_formal_artifact_save_hook_can_read_budget_diagnostics():
    service, document, baseline, _, _, _, _ = fixture()
    service._provider = SimpleNamespace(suggest_review_batch=AsyncMock(
        return_value=CurrentEvidenceBatchResult((), (), responses()),
    ))
    service._artifacts = SimpleNamespace(store_evaluation_evidence=AsyncMock())
    service._save_summary_response = AsyncMock(wraps=service._save_summary_response)
    await service.apply(
        tenant_id="tenant", document=document, baseline=baseline, context=None,
        current_run_id="synthetic-run", review_candidates=candidates(),
        schema_fields=schema(), field_summary=summaries(),
    )
    prepared = service._save_summary_response.await_args.args[3]
    assert prepared.budget_diagnostics[-1].current_sent_count == 1
    service._artifacts.store_evaluation_evidence.assert_awaited_once()
    saved = service._artifacts.store_evaluation_evidence.await_args.kwargs["payload"]
    assert saved["budget_diagnostics"][-1]["current_sent_count"] == 1
    assert saved["processing_policy"]["label_fragments"] == "label-fragments-v1"
    assert "current_value" not in saved["budget_diagnostics"][-1]
    assert saved["coverage"] and saved["sent_references"]
