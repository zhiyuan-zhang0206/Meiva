import os

import pytest

from agent.preparation.prompt.conversation import (
    harness_user_reply_section,
    user_reply_section,
)
from agent.preparation.prompt.live import LiveSdk, SectionInputs
from agent.preparation.prompt.skill_selection import SkillView
from agent.preparation.prompt.system_prompt import build_system_prompt
from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER, REPLY_VISIBILITY_RULE
from base.api_contracts.agent_contract import Harness
from base.config.tests.configuration import defaults, fixture_slices
from base.host.env.agent_slices import AgentSlices
from base.lm.providers.registry import build_model_catalog
from base.packages.plugins.extensions import EMPTY
from base.paths import meiva_home

ENVIRON = dict(os.environ)


def _slices(**changes: object) -> AgentSlices:
    return fixture_slices(default_reader=defaults(**changes))


def _inputs(slices: AgentSlices, *, harness: Harness | None = None) -> SectionInputs:
    return SectionInputs(
        slices,
        build_model_catalog(home=meiva_home()),
        LiveSdk(SkillView((), (), (), ()), (), ()),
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


@pytest.mark.parametrize("mode", ["prefix", "naive"])
@pytest.mark.parametrize("fast_ack", [False, True])
def test_user_attention_is_shared_across_modes(mode: str, fast_ack: bool) -> None:
    inputs = _inputs(_slices(agent__user_delivery_mode=mode, agent__fast_acknowledgement=fast_ack))
    canonical = _inputs(_slices(agent__fast_acknowledgement=fast_ack))
    _, attention = _blocks(user_reply_section(canonical))

    for render in (user_reply_section, harness_user_reply_section):
        rendered = render(inputs)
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


def test_naive_mode_uses_its_own_delivery_syntax() -> None:
    syntax, _ = _blocks(user_reply_section(_inputs(_slices(agent__user_delivery_mode="naive"))))
    assert DISPLAY_TO_USER not in syntax and HIDE_FROM_USER not in syntax
    assert "Ordinary assistant text is user-visible" in syntax


def test_the_retired_sdk_delivery_mode_is_refused_by_configuration() -> None:
    from base.config.domains.agent.settings import AgentSettings

    with pytest.raises(ValueError, match="sdk user-delivery mode is retired"):
        _ = AgentSettings.model_validate({"MEIVA_USER_DELIVERY_MODE": "sdk"})


@pytest.mark.parametrize("mode", ["prefix", "naive"])
def test_only_claude_prefix_handoff_has_terminal_summary_guidance(mode: str) -> None:
    slices = _slices(agent__user_delivery_mode=mode)
    claude = harness_user_reply_section(_inputs(slices, harness=Harness.CLAUDE_CODE))
    ordinary = harness_user_reply_section(_inputs(slices, harness=Harness.CODEX))
    assert ("terminal-style final summary" in claude) is (mode == "prefix")
    assert "terminal-style final summary" not in ordinary
    assert _blocks(claude)[1:] == _blocks(ordinary)[1:]


def test_full_native_prompt_includes_delivery_policy_without_plugins() -> None:
    slices = _slices()
    prompt = build_system_prompt(
        EMPTY,
        slices,
        agent_id=1,
        catalog=build_model_catalog(home=meiva_home()),
        home=meiva_home(),
        environ=ENVIRON,
    )
    assert prompt.count(user_reply_section(_inputs(slices))) == 1
    assert "`meiva.agents.spawn(machine=...)`" in prompt
    assert "File-driven workflow for complex tasks" not in prompt
