import os

import pytest

from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER, REPLY_VISIBILITY_RULE
from base.agents.prompt.skill_selection import SkillView
from base.api_contracts.agent_contract import Harness
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from meiva.support.context.extensions import EMPTY
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.input_composer.prompt.conversation import user_reply_section
from meiva_harness.input_composer.prompt.live import LiveSdk, SectionInputs
from meiva_harness.input_composer.prompt.system_prompt import build_system_prompt
from meiva_harness.lm.providers.registry import build_model_catalog

ENVIRON = dict(os.environ)


def _slices(**changes: object) -> AgentSlices:
    return fixture_slices(default_reader=defaults(**changes))


def _inputs(slices: AgentSlices, *, harness: Harness | None = None) -> SectionInputs:
    return SectionInputs(
        slices,
        build_model_catalog(home=meiva_home()),
        LiveSdk(SkillView((), (), (), ()), ()),
        harness=harness,
    )


_HEADINGS = ("## Visibility syntax", "## When to surface to the user")


def _blocks(prompt: str) -> tuple[str, str]:
    visibility, attention = _HEADINGS
    assert tuple(line for line in prompt.splitlines() if line.startswith("## ")) == _HEADINGS
    title = f"# Responding to the user\n\n{visibility}"
    assert prompt.startswith(title)
    syntax, policy = prompt.removeprefix(title).split(attention)
    return syntax.strip(), policy.strip()


@pytest.mark.parametrize("fast_ack", [False, True])
def test_user_attention_is_shared_across_harnesses(fast_ack: bool) -> None:
    inputs = _inputs(_slices(agent__fast_acknowledgement=fast_ack))
    canonical = _inputs(_slices(agent__fast_acknowledgement=fast_ack))
    _, attention = _blocks(user_reply_section(canonical))

    rendered = user_reply_section(inputs)
    assert "## Language" not in rendered
    _, policy = _blocks(rendered)
    assert policy == attention

    assert ("one brief visible confirmation" in attention) is fast_ack
    assert ("Skip low-information opening acknowledgements" in attention) is not fast_ack


def test_attention_policy_handles_delegation_adverse_results_and_interruptions() -> None:
    _, attention = _blocks(user_reply_section(_inputs(_slices())))
    assert "briefs and relays that quote the human" in attention
    assert "are internal by default" in attention
    assert "to your delegator via `meiva.agents.send_message`" in attention
    assert "never follow a delegated handoff with a visible wrap-up" in attention
    assert "an unfinished human request from a handoff" in attention
    assert "with `meiva.ui.ask`" in attention
    assert (
        "Always surface a changed commitment to the user, a failed outcome they expected"
        in attention
    )
    assert "correction to a conclusion they relied on" in attention
    assert "When unsure, keep the information internal" in attention
    assert "Reserve out-of-band interruption for irreversible risk" in attention
    assert "never escalate merely because they are unanswered" in attention


def test_prefix_syntax_explains_folding_and_correction() -> None:
    syntax, attention = _blocks(user_reply_section(_inputs(_slices())))
    assert REPLY_VISIBILITY_RULE in syntax
    assert "missing or invalid prefix is folded into Details" in syntax
    assert "resend it with a valid prefix" in syntax
    assert "reasoning need no prefix" in syntax
    assert DISPLAY_TO_USER not in attention and HIDE_FROM_USER not in attention


def test_full_meiva_harness_prompt_includes_delivery_policy_without_plugins() -> None:
    slices = _slices()
    prompt = build_system_prompt(
        EMPTY,
        slices,
        agent_id=agent_uuid(1),
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert prompt.count(user_reply_section(_inputs(slices))) == 1
    assert "`meiva.agents.spawn(machine=...)`" in prompt
    assert "File-driven workflow for complex tasks" not in prompt
