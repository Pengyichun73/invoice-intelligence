import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from branch_acceptance.maintenance_recovery import require_committed_switch
from branch_acceptance.shared_probe import require_compensation_proof


def facts():
    return {
        "state": {"release_reference": {"checksum": "target"}, "owner": "publication",
                  "paused": True, "in_flight": 0, "services_consistent": True},
        "receipt": {"acceptance_reference": {"checksum": "target"},
                    "previous_reference": {"checksum": "old"}},
        "target": {"checksum": "target"}, "previous": {"checksum": "old"},
        "publication_id": "publication", "locked": False, "rolled_back": False,
    }


def test_committed_pair_allows_proof_recovery():
    require_committed_switch(**facts())


@pytest.mark.parametrize("field,value", [
    ("release_reference", {"checksum": "other"}), ("owner", "other"),
    ("paused", False), ("in_flight", 1), ("services_consistent", False),
])
def test_changed_runtime_blocks_recovery(field, value):
    data = facts()
    data["state"][field] = value
    with pytest.raises(RuntimeError, match="FactsMismatch"):
        require_committed_switch(**data)


@pytest.mark.parametrize("field,value", [
    ("receipt", None), ("locked", True), ("rolled_back", True),
    ("previous", {"checksum": "changed"}), ("target", {"checksum": "changed"}),
])
def test_missing_or_conflicting_receipt_blocks_recovery(field, value):
    data = facts()
    data[field] = value
    with pytest.raises(RuntimeError, match="FactsMismatch"):
        require_committed_switch(**data)


def compensation_facts():
    target, previous = {"checksum": "target"}, {"checksum": "previous"}
    return {
        "target": target, "previous": previous,
        "state": {"release_reference": target, "services_consistent": True,
                  "paused": False, "in_flight": 0},
        "records": {
            name: {"status": "completed", "payload": {
                "status": status, "acceptance_reference": reference,
            }}
            for name, status, reference in (
                ("activate", "rolled_back", previous),
                ("switch_restored", None, previous),
                ("activate_attempt_2", "completed", target),
                ("activate_attempt_2_switch_verified", None, target),
            )
        },
    }


def test_saved_compensation_requires_both_real_attempts():
    require_compensation_proof(**compensation_facts())


@pytest.mark.parametrize("stage", list(compensation_facts()["records"]))
@pytest.mark.parametrize("change", ["missing", "in_progress", "wrong_reference"])
def test_saved_compensation_rejects_incomplete_or_mismatched_stage(stage, change):
    data = compensation_facts()
    if change == "missing":
        del data["records"][stage]
    elif change == "in_progress":
        data["records"][stage]["status"] = "in_progress"
    else:
        data["records"][stage]["payload"]["acceptance_reference"] = {"checksum": "other"}
    with pytest.raises(RuntimeError, match="ProofMismatch"):
        require_compensation_proof(**data)


@pytest.mark.parametrize("field,value", [
    ("release_reference", {"checksum": "other"}), ("services_consistent", False),
    ("paused", True), ("in_flight", 1),
])
def test_saved_compensation_rejects_changed_runtime(field, value):
    data = compensation_facts()
    data["state"][field] = value
    with pytest.raises(RuntimeError, match="ProofMismatch"):
        require_compensation_proof(**data)


def test_saved_compensation_rejects_target_as_previous():
    data = compensation_facts()
    data["previous"] = data["target"]
    with pytest.raises(RuntimeError, match="ProofMismatch"):
        require_compensation_proof(**data)
