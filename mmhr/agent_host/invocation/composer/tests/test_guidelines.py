from __future__ import annotations

import pytest

from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER
from base.agents.to_user.models import DOCUMENT_FILENAME
from base.api_contracts.runtime.agent.agent_contract import Harness
from mmhr.agent_host.invocation.composer.guidelines import startup_guidelines
from mmhr.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings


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


@pytest.mark.parametrize("harness", list(Harness))
def test_peer_reporting_in_the_startup_prompt_requires_a_reason_to_wake_the_recipient(
    harness: Harness,
) -> None:
    text = startup_guidelines(prompt_settings().slices, harness=harness, model=None)
    rules = text.split("## When to surface to the user")[1].split("\n# ")[0]
    assert "`meiva-fleet` reporting contract" in rules
    assert "a result they can act on now" in rules
    assert "a decision or blocker they must resolve" in rules
    assert "a material change to a current commitment or risk" in rules
    assert "Keep routine progress, waiting, and acknowledgments in your working record." in rules
    assert "Report to whoever gave you the work" not in rules


@pytest.mark.parametrize("harness", list(Harness))
def test_a_message_after_another_wake_is_measured_against_what_the_user_expects(
    harness: Harness,
) -> None:
    text = startup_guidelines(prompt_settings().slices, harness=harness, model=None)
    rules = text.split("## When to surface to the user")[1].split("\n# ")[0]
    anchor = next(line for line in rules.splitlines() if "what the user expects now" in line)
    assert all(part in anchor for part in ("request", "doubts", "last displayed message"))
    whole, changed, urgent = (line for line in rules.splitlines() if line[:1].isdigit())
    assert "finished as a whole" in whole
    assert "believe or expect has changed" in changed
    assert "only they can take" in urgent


@pytest.mark.parametrize("harness", list(Harness))
def test_expected_progress_goes_where_the_user_looks_for_it(harness: Harness) -> None:
    text = startup_guidelines(prompt_settings().slices, harness=harness, model=None)
    rules = text.split("## When to surface to the user")[1].split("\n# ")[0]
    expected = next(line for line in rules.splitlines() if line.startswith("Progress they already"))
    assert "`meiva.ui.set_steps`" in expected and f"`{DOCUMENT_FILENAME}`" in expected
    assert "finished result back" not in rules


def test_a_reply_is_kept_short_unless_the_agent_is_set_otherwise() -> None:
    usual, off = prompt_settings(), prompt_settings(prompt_output_conciseness_enabled=False)
    texts = [
        startup_guidelines(settings.slices, harness=Harness.CODEX, model=None)
        for settings in (usual, off)
    ]
    assert ["\n# Keep replies short\n" in text for text in texts] == [True, False]


@pytest.mark.parametrize("harness", list(Harness))
def test_a_short_reply_still_says_what_is_in_doubt(harness: Harness) -> None:
    text = startup_guidelines(prompt_settings().slices, harness=harness, model=None)
    rule = text.split("\n# Keep replies short\n")[1].split("\n# ")[0]
    assert "reads only its opening lines" in rule
    assert "A doubt or a failed check stays in the message" in rule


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


@pytest.mark.parametrize("harness", list(Harness))
def test_only_antigravity_is_told_what_its_restart_notice_covers(harness: Harness) -> None:
    text = startup_guidelines(prompt_settings().slices, harness=harness, model=None)
    rules = text.split("# Working across turns\n")[1].split("\n# ")[0]
    notices = [line for line in rules.splitlines() if "due to server restart" in line]
    assert len(notices) == (1 if harness is Harness.ANTIGRAVITY else 0)
    assert all("`meiva.agents`" in line and "`meiva.schedules`" in line for line in notices)
