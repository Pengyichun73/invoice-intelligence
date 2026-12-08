"""原签发契约继续运行，新契约独立验收；不发送远程请求。"""

import asyncio
import json
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from test_accuracy_publication import fixture
from test_paired_index_publication import harness
from test_vision_structured_contract import _image, _response_payload

from invoice_intelligence.application.errors import ResourceConflictError
from invoice_intelligence.application.services.extraction_binding_context import (
    bound_vision_prompt_version,
    current_isolated_binding,
    isolated_binding_scope,
    pinned_release_runtime_supported,
    released_runtime_versions_compatible,
)
from invoice_intelligence.domain.extraction import VisionPromptContext
from invoice_intelligence.domain.invoice import InvoiceExtraction
from invoice_intelligence.infrastructure.qwen.vision import QwenVisionExtractionProvider

OLD = "invoice-vision-extraction-v4-date-only"
NEW = "invoice-vision-extraction-v5-evidence-keys"


def runtime(prompt):
    return {"schema_version": "5.0.0", "vision_prompt": prompt,
            "vision_model": "synthetic", "matching_model": "synthetic"}


@pytest.mark.parametrize("change", [None, "schema_version", "matching_prompt", "vision_prompt"])
def test_only_installed_pinned_prompt_can_be_executed(change):
    published, candidate = runtime(OLD), runtime(NEW)
    if change:
        candidate[change] = "unknown"
    assert pinned_release_runtime_supported(published, candidate) is (change is None)
    assert not released_runtime_versions_compatible(published, candidate)


@pytest.mark.asyncio
async def test_old_acceptance_is_fully_checked_without_mutating_candidate_runtime():
    service, pins = fixture()
    pins["runtime_versions"] = runtime(OLD)
    service._runtime_versions = runtime(NEW)
    saved = {"binding": deepcopy(pins)}
    service._load_record_metadata = AsyncMock(return_value=saved)
    seen = []

    async def full_read(self, tenant, reference, kind, **options):
        seen.append((dict(self._runtime_versions), options))
        await self.verify_pins(tenant, pins, kind="catalog",
                               allow_released_model_migration=options["allow_released_model_migration"])
        return saved

    with patch.object(type(service), "_read_record", full_read):
        result = await service.require_record(
            "tenant", {"object_id": "signed", "checksum": "a" * 64}, "catalog",
            require_active=True, allow_released_model_migration=True,
        )
        assert result == saved
        assert seen[0][0]["vision_prompt"] == OLD
        assert seen[0][1]["require_active"] is True
        service._semantics.verified_index_digest.assert_awaited_once()
        with pytest.raises(ResourceConflictError, match="runtime changed"):
            await service.require_record("tenant", {}, "catalog")
    assert service.runtime_versions == runtime(NEW)


@pytest.mark.asyncio
async def test_bound_prompt_is_task_local_restored_and_tenant_scoped():
    async def extract(tenant, prompt):
        binding = {"tenant_id": tenant, "purpose": "accuracy_validation",
                   "runtime_versions": runtime(prompt)}
        with isolated_binding_scope(binding):
            await asyncio.sleep(0)
            assert bound_vision_prompt_version(NEW) == prompt
            with pytest.raises(ResourceConflictError, match="tenant mismatch"):
                current_isolated_binding("other")
            with isolated_binding_scope({**binding, "runtime_versions": runtime("unknown")}):
                with pytest.raises(ResourceConflictError, match="prompt unavailable"):
                    bound_vision_prompt_version(NEW)
            assert bound_vision_prompt_version(NEW) == prompt
    await asyncio.gather(extract("old", OLD), extract("candidate", NEW))
    assert bound_vision_prompt_version(NEW) == NEW


@pytest.mark.asyncio
async def test_pair_switch_requires_both_signed_contracts_and_preserves_previous():
    service, context, old, new, current = harness()
    require = service._accuracy.require_record.side_effect
    previous = (await require("tenant", old, "memory"))["binding"]
    target = (await require("tenant", new, "memory"))["binding"]
    previous["runtime_versions"] = runtime(OLD)
    target["runtime_versions"] = runtime(NEW)
    await service.activate(context, old, new)
    assert previous["runtime_versions"]["vision_prompt"] == OLD
    assert current["index_version"] == "new-case"
    assert any(call.args[1] == new and not call.kwargs.get("allow_released_model_migration")
               for call in service._accuracy.require_record.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,purpose", [(OLD, "released_memory"), (NEW, "accuracy_validation")])
async def test_actual_chat_adapter_uses_bound_prompt_and_evidence_shape(prompt, purpose):
    payload = _response_payload(list(InvoiceExtraction.model_fields))
    if prompt == NEW:
        payload["evidence"] = {
            item["field_path"]: {key: value for key, value in item.items() if key != "field_path"}
            for item in payload["evidence"]
        }
    client = SimpleNamespace(create_chat=AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))],
    )))
    provider = QwenVisionExtractionProvider(
        client=client, payload_guard=Mock(), model="synthetic", schema_max_retries=0,
        prompt_version=NEW,
    )
    with isolated_binding_scope({"tenant_id": "tenant", "purpose": purpose,
                                 "runtime_versions": runtime(prompt)}):
        await provider.extract((_image(),), InvoiceExtraction, VisionPromptContext(), "synthetic")
    client.create_chat.assert_awaited_once()
    schema = client.create_chat.await_args.kwargs["response_format"]["json_schema"]["schema"]
    evidence = schema["properties"]["evidence"]
    assert evidence["type"] == ("object" if prompt == NEW else "array")
    if prompt == NEW:
        assert set(evidence["required"]) == set(InvoiceExtraction.model_fields)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "source", "evidence", "active", "tenant", "policy"])
async def test_pinned_release_rechecks_real_record_and_dynamic_authorization(failure):
    from invoice_intelligence.application.services.accuracy_publication import POLICY_VERSION

    service, pins = fixture()
    pins["runtime_versions"] = runtime(OLD)
    service._runtime_versions = runtime(NEW)
    evidence = {"run_id": "run", "binding": pins}
    checksum = sha256(json.dumps(
        evidence, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    record = {
        "version": POLICY_VERSION, "kind": "memory", "tenant_id": "tenant",
        "binding": pins, "run_id": "run", "document_id": "document",
        "document_checksum": "e" * 64, "gold_document_id": "gold",
        "gold_checksum": "f" * 64, "targets": ["is_seal"],
        "sources": await service.source_facts("tenant", pins, ("example",)),
        "evidence_checksums": {stage: checksum for stage in ("baseline", "memory", "suggestion")},
        "passed": True, "incorrect_auto_passes": 0, "actual_mode": "shadow",
        "pattern_scoring_applications": 0, "pattern_ranking_applications": 1,
    }
    service._artifacts.load_pattern_acceptance.return_value = record
    service._artifacts.load_isolated_run_stage.return_value = evidence
    service._semantics.get_active_index_version = AsyncMock(return_value=SimpleNamespace(
        index_version=SimpleNamespace(value="semantic"),
    ))
    service._examples.get_active_version = AsyncMock(return_value=SimpleNamespace(value="patterns"))
    if failure == "source":
        service._admissions.get.return_value.revision += 1
    elif failure == "evidence":
        service._artifacts.load_isolated_run_stage.return_value = {"changed": True}
    elif failure == "active":
        service._examples.get_active_version.return_value.value = "other"
    elif failure == "tenant":
        record["tenant_id"] = "other"
    elif failure == "policy":
        service._runtime_versions["binding_policy"] = "changed"
    reference = {"object_id": "signed", "checksum": "a" * 64}
    if failure is None:
        assert await service.require_record(
            "tenant", reference, "memory", require_active=True,
            allow_released_model_migration=True,
        ) == record
        with pytest.raises(ResourceConflictError):
            await service.require_record("tenant", reference, "memory")
    else:
        with pytest.raises(ResourceConflictError):
            await service.require_record(
                "tenant", reference, "memory", require_active=True,
                allow_released_model_migration=True,
            )
    assert service.runtime_versions["vision_prompt"] == NEW
