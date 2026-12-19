from __future__ import annotations

import pytest

from base.api_contracts.agent_contract import (
    HARNESS_ADAPTER_FACTS,
    LAUNCHABLE_HARNESSES,
    Harness,
    HarnessAdapterFacts,
    HarnessAdapterKind,
    harness_adapter_facts,
    is_built_in,
)


def test_harness_adapter_facts_cover_every_harness() -> None:
    assert set(HARNESS_ADAPTER_FACTS) == set(Harness)
    assert (
        frozenset({Harness.MEIVA, Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY})
        == LAUNCHABLE_HARNESSES
    )


@pytest.mark.parametrize(
    ("harness", "kind", "launchable"),
    [
        (Harness.MEIVA, HarnessAdapterKind.BUILT_IN, True),
        (Harness.CLAUDE_CODE, HarnessAdapterKind.EXTERNAL_CLI, True),
        (Harness.CODEX, HarnessAdapterKind.EXTERNAL_CLI, True),
        (Harness.ANTIGRAVITY, HarnessAdapterKind.EXTERNAL_CLI, True),
    ],
)
def test_harness_adapter_fact_matrix(
    harness: Harness, kind: HarnessAdapterKind, launchable: bool
) -> None:
    assert harness_adapter_facts(harness) == HarnessAdapterFacts(kind=kind, launchable=launchable)
    assert harness_adapter_facts(harness.value) == harness_adapter_facts(harness)
    assert is_built_in(harness) is (kind is HarnessAdapterKind.BUILT_IN)


def test_harness_adapter_facts_select_the_adapter_and_its_contract() -> None:
    assert harness_adapter_facts(None) == HARNESS_ADAPTER_FACTS[Harness.MEIVA]
    assert is_built_in(None) is False
    assert harness_adapter_facts("claude_code") == HARNESS_ADAPTER_FACTS[Harness.CLAUDE_CODE]
    with pytest.raises(ValueError, match="unknown harness"):
        harness_adapter_facts("unknown")
