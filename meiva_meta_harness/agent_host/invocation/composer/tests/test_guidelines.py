from __future__ import annotations

import pytest

from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER
from base.api_contracts.agent_contract import Harness
from meiva_meta_harness.agent_host.invocation.composer.guidelines import startup_guidelines
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings

_TONE = "# Communicating with the user"


@pytest.mark.parametrize("harness", list(Harness))
def test_every_harness_gets_the_same_working_rules(harness: Harness) -> None:
    text = startup_guidelines(prompt_settings().slices, harness=harness, model=None)
    headings = [line for line in text.splitlines() if line.startswith("# ")]
    assert headings == [
        "# Keep It Simple",
        "# Remembering across sessions",
        "# Responding to the user",
        "# Before irreversible or outward-facing actions",
        "# Temporal awareness",
        "# Invest in the future",
    ]


def test_the_attention_rules_name_the_prefix_for_each_kind_of_wake() -> None:
    text = startup_guidelines(prompt_settings().slices, harness=Harness.CLAUDE_CODE, model=None)
    rules = text.split("## When to surface to the user")[1].split("\n# ")[0]
    human, other = (line for line in rules.splitlines() if line.startswith("- **"))
    assert DISPLAY_TO_USER in human and HIDE_FROM_USER not in human
    assert HIDE_FROM_USER in other and DISPLAY_TO_USER not in other


def test_user_tone_follows_the_harness_and_the_model() -> None:
    slices = prompt_settings().slices

    def text(harness: Harness, model: str) -> str:
        return startup_guidelines(slices, harness=harness, model=model)

    assert _TONE in text(Harness.ANTIGRAVITY, "gemini-3.8-flash")
    assert _TONE in text(Harness.MEIVA, "gemini-3.8-flash")
    assert _TONE not in text(Harness.MEIVA, "claude-opus-5-6")
    assert _TONE not in text(Harness.ANTIGRAVITY, "claude-opus-5-6")
    assert _TONE not in text(Harness.CLAUDE_CODE, "claude-opus-5-6")


@pytest.mark.parametrize(
    ("setting", "heading"),
    [
        ("prompt_keep_it_simple_enabled", "# Keep It Simple"),
        ("prompt_memory_behavior_enabled", "# Remembering across sessions"),
        ("prompt_user_tone_enabled", _TONE),
        ("prompt_output_conciseness_enabled", "# Output shape"),
        ("prompt_action_caution_enabled", "# Before irreversible"),
        ("prompt_temporal_awareness_enabled", "# Temporal awareness"),
        ("prompt_invest_future_enabled", "# Invest in the future"),
    ],
)
def test_a_section_can_be_switched_off(setting: str, heading: str) -> None:
    def text(enabled: bool) -> str:
        settings = prompt_settings(None, **{setting: enabled})
        return startup_guidelines(
            settings.slices, harness=Harness.ANTIGRAVITY, model="gemini-4-neon"
        )

    assert heading in text(True)
    assert heading not in text(False)


def test_memory_rules_need_an_injected_memory_index() -> None:
    settings = prompt_settings(
        memory_index_inject_enabled=False, memory_per_agent_inject_enabled=False
    )
    text = startup_guidelines(settings.slices, harness=Harness.CODEX, model=None)
    assert "# Remembering across sessions" not in text
