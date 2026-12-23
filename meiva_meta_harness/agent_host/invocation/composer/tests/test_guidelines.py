from __future__ import annotations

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
