import pytest

from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, setting_str
from meiva_harness.lm.catalog import ModelCatalog


def test_the_default_skill_recall_model_is_a_registered_decision_model(
    model_catalog: ModelCatalog,
) -> None:
    assert setting_str("skill_recall_model") in model_catalog.decisions.models


@pytest.mark.parametrize("enabled", [False, True])
def test_fast_acknowledgement_overlay_inherits_or_overrides(enabled: bool) -> None:
    overridden = AgentSlices.resolve(
        {"fast_acknowledgement": enabled},
        default_reader=defaults(agent__fast_acknowledgement=not enabled),
    )
    assert overridden.prompt.fast_acknowledgement is enabled
    inherited = AgentSlices.resolve(
        None, default_reader=defaults(agent__fast_acknowledgement=enabled)
    )
    assert inherited.prompt.fast_acknowledgement is enabled
