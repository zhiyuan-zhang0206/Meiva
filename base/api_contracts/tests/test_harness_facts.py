from __future__ import annotations

import pytest

from base.api_contracts.runtime.agent.agent_contract import (
    HARNESS_ADAPTER_FACTS,
    Harness,
    harness_adapter_facts,
    is_built_in,
)


def test_harness_adapter_facts_select_the_adapter_and_its_contract() -> None:
    assert harness_adapter_facts(None) == HARNESS_ADAPTER_FACTS[Harness.MEIVA]
    assert is_built_in(None) is False
    assert harness_adapter_facts("claude_code") == HARNESS_ADAPTER_FACTS[Harness.CLAUDE_CODE]
    with pytest.raises(ValueError, match="unknown harness"):
        harness_adapter_facts("unknown")
