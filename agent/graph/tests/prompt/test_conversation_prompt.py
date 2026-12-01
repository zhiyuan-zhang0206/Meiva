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
from base.config.tests.configuration import defaults
from base.host.env.agent_slices import AgentSlices
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import EMPTY
from base.paths import meiva_home

ENVIRON = dict(os.environ)


def _slices(**changes: object) -> AgentSlices:
    return AgentSlices.resolve(default_reader=defaults(**changes))


def _inputs(slices: AgentSlices, *, harness: Harness | None = None) -> SectionInputs:
    return SectionInputs(
        slices,
        build_model_catalog(home=meiva_home()),
        LiveSdk(SkillView((), (), (), ()), (), ()),
        harness=harness,
    )


_HEADINGS = ("## Visibility syntax", "## When to surface to the user", "## Language")


def _blocks(prompt: str) -> tuple[str, str, str]:
    visibility, attention, language = _HEADINGS
    assert tuple(line for line in prompt.splitlines() if line.startswith("## ")) == _HEADINGS
    title = f"# Responding to the user\n\n{visibility}"
    assert prompt.startswith(title)
    syntax, policy = prompt.removeprefix(title).split(attention)
    policy, language_text = policy.split(language)
    return syntax.strip(), policy.strip(), language_text.strip()


@pytest.mark.parametrize("mode", ["prefix", "sdk", "naive"])
@pytest.mark.parametrize("fast_ack", [False, True])
def test_user_attention_and_language_are_shared_across_modes(mode: str, fast_ack: bool) -> None:
    inputs = _inputs(_slices(agent__user_delivery_mode=mode, agent__fast_acknowledgement=fast_ack))
    canonical = _inputs(_slices(agent__fast_acknowledgement=fast_ack))
    _, attention, language = _blocks(user_reply_section(canonical))

    for render in (user_reply_section, harness_user_reply_section):
        _, policy, language_text = _blocks(render(inputs))
        assert policy == attention
        assert language_text == language

    assert ("one brief visible confirmation" in attention) is fast_ack
    assert ("Skip low-information opening acknowledgements" in attention) is not fast_ack


def test_attention_policy_handles_delegation_adverse_results_and_interruptions() -> None:
    _, attention, _ = _blocks(user_reply_section(_inputs(_slices())))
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


def test_language_policy_preserves_precedence() -> None:
    _, _, language = _blocks(user_reply_section(_inputs(_slices())))
    assert (
        "then preferences from memory or project instructions, then the latest human message"
        in language
    )
    assert "and peer messages do not reset that choice" in language


def test_prefix_syntax_explains_folding_and_correction() -> None:
    syntax, attention, _ = _blocks(user_reply_section(_inputs(_slices())))
    assert REPLY_VISIBILITY_RULE in syntax
    assert "missing or invalid prefix is folded into Details" in syntax
    assert "resend it with a valid prefix" in syntax
    assert "reasoning need no prefix" in syntax
    assert DISPLAY_TO_USER not in attention and HIDE_FROM_USER not in attention


@pytest.mark.parametrize("mode", ["sdk", "naive"])
def test_nonprefix_modes_use_their_own_delivery_syntax(mode: str) -> None:
    syntax, _, _ = _blocks(user_reply_section(_inputs(_slices(agent__user_delivery_mode=mode))))
    assert DISPLAY_TO_USER not in syntax and HIDE_FROM_USER not in syntax
    if mode == "sdk":
        assert "meiva.ui.publish(None)" in syntax
        assert "including final summaries, is folded into Details" in syntax
    else:
        assert "Ordinary assistant text is user-visible" in syntax
        assert "meiva.ui.publish" not in syntax


@pytest.mark.parametrize("mode", ["prefix", "sdk", "naive"])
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
