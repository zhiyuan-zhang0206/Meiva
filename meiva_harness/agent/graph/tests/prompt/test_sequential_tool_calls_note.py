import os

import pytest

from base.host.env.agent_slices import setting_default
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from meiva.support.context.extensions import EMPTY
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.input_composer.prompt.system_prompt import build_system_prompt
from meiva_harness.lm.providers.registry import build_model_catalog

ENVIRON = dict(os.environ)

_SENTENCE = "Several tool calls in one response run one at a time, in the order given"


def _prompt(**changes: object) -> str:
    return build_system_prompt(
        EMPTY,
        fixture_slices(default_reader=defaults(**changes)),
        agent_id=agent_uuid(1),
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )


def test_sequential_note_defaults_to_off() -> None:
    assert setting_default("prompt_sequential_tool_calls_enabled") is False
    prompt = _prompt()
    assert _SENTENCE not in prompt
    assert "tool calls.\n\nBefore using any `meiva.*` function" in prompt


@pytest.mark.parametrize("sdk_overview", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
def test_sequential_note_gating(enabled: bool, sdk_overview: bool) -> None:

    prompt = _prompt(
        agent__prompt_sequential_tool_calls_enabled=enabled,
        agent__prompt_sdk_overview_enabled=sdk_overview,
    )

    assert (_SENTENCE in prompt) is enabled
    assert "{_SEQUENTIAL_TOOL_CALLS}" not in prompt
    if enabled:
        assert "an error in one does not stop the later ones" in prompt
