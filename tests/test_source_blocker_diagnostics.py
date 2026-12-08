import importlib.util
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location(
    "source_blocker_audit", Path(__file__).parents[1] / "scripts/audit-source-qualification.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_context_diagnostic_distinguishes_position_from_text_without_value_leak():
    anchor = SimpleNamespace(
        anchor_id="anchor",
        text="PRIVATE_VALUE",
        is_negative=False,
        relation=SimpleNamespace(value="adjacent"),
        max_distance=10,
    )
    definition = SimpleNamespace(
        aliases=[
            SimpleNamespace(eligible_for_binding=True, alias_text="Label", context_anchors=[anchor])
        ]
    )
    result = module.context_checks(
        definition,
        {
            "observed_label": "Label",
            "current_value_text": "PRIVATE_VALUE",
            "context_observations": [
                {"text": "PRIVATE_VALUE", "relation": "same_row", "distance": 50}
            ],
        },
    )
    assert result[0]["text_match_count"] == 1
    assert result[0]["is_current_value"]
    assert not result[0]["matching_observations"][0]["relation_passed"]
    assert not result[0]["matching_observations"][0]["distance_passed"]
    assert "PRIVATE_VALUE" not in str(result)


def test_context_diagnostic_does_not_invent_missing_observations():
    assert module.context_checks(None, {}) == []
