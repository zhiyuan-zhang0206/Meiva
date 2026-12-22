import os

from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from meiva.support.context.extensions import EMPTY
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.input_composer.prompt.system_prompt import build_system_prompt
from meiva_harness.lm.providers.registry import build_model_catalog

ENVIRON = dict(os.environ)


def _slices(**changes: object) -> AgentSlices:
    return fixture_slices(default_reader=defaults(**changes))


def _full_prompt(**changes: object) -> str:
    return build_system_prompt(
        EMPTY,
        _slices(**changes),
        agent_id=agent_uuid(1),
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )


def test_ui_delivery_is_off_by_default() -> None:
    assert "# Deliver through the UI" not in _full_prompt()
    assert "# Deliver through the UI" in _full_prompt(agent__prompt_ui_delivery_enabled=True)
