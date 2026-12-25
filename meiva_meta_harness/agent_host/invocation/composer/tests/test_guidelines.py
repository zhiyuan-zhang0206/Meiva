from __future__ import annotations

import pytest

from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER
from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.composer.guidelines import startup_guidelines
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings


def test_the_attention_rules_name_the_prefix_for_each_kind_of_wake() -> None:
    text = startup_guidelines(prompt_settings().slices, harness=Harness.CLAUDE_CODE, model=None)
    rules = text.split("## When to surface to the user")[1].split("\n# ")[0]
    human, other = (line for line in rules.splitlines() if line.startswith("- **"))
    assert DISPLAY_TO_USER in human and HIDE_FROM_USER not in human
    assert HIDE_FROM_USER in other and DISPLAY_TO_USER not in other


def test_the_display_rule_after_another_wake_has_three_exceptions() -> None:
    text = startup_guidelines(prompt_settings().slices, harness=Harness.CODEX, model=None)
    rules = text.split("## When to surface to the user")[1].split("\n# ")[0]
    assert [line[:2] for line in rules.splitlines() if line[:1].isdigit()] == ["1.", "2.", "3."]


def test_a_reply_is_kept_short_unless_the_agent_is_set_otherwise() -> None:
    usual, off = prompt_settings(), prompt_settings(prompt_output_conciseness_enabled=False)
    texts = [
        startup_guidelines(settings.slices, harness=Harness.CODEX, model=None)
        for settings in (usual, off)
    ]
    assert ["\n# Keep replies short\n" in text for text in texts] == [True, False]


@pytest.mark.parametrize("harness", list(Harness))
def test_every_harness_is_told_to_hand_out_independent_work(harness: Harness) -> None:
    usual, off = prompt_settings(), prompt_settings(prompt_delegation_check_enabled=False)
    texts = [
        startup_guidelines(settings.slices, harness=harness, model=None)
        for settings in (usual, off)
    ]
    assert ["`meiva.agents.spawn" in text for text in texts] == [True, False]
    assert ["`meiva.agents.list_agents" in text for text in texts] == [True, False]


def test_the_answer_to_the_human_closes_the_turn() -> None:
    text = startup_guidelines(prompt_settings().slices, harness=Harness.CLAUDE_CODE, model=None)
    human = next(line for line in text.splitlines() if line.startswith("- **The human"))
    assert "last message of the turn" in human


@pytest.mark.parametrize("harness", list(Harness))
def test_only_claude_is_told_that_text_before_a_tool_is_summarized(harness: Harness) -> None:
    text = startup_guidelines(prompt_settings().slices, harness=harness, model=None)
    assert ("replaces it with a short summary" in text) == (harness is Harness.CLAUDE_CODE)
