from __future__ import annotations

import pytest

from base.api_contracts.agent_contract import (
    HARNESS_ADAPTER_FACTS,
    HARNESS_CAPABILITIES,
    LAUNCHABLE_HARNESSES,
    UNKNOWN_HARNESS_CAPABILITIES,
    Harness,
    HarnessAdapterFacts,
    HarnessAdapterKind,
    HarnessCapabilities,
    harness_adapter_facts,
    harness_capabilities,
    is_built_in,
)


def test_harness_capabilities_covers_every_harness() -> None:
    assert set(HARNESS_CAPABILITIES) == set(Harness)


@pytest.mark.parametrize(
    ("harness", "expected"),
    [
        (
            Harness.MEIVA,
            HarnessCapabilities(
                can_fork=True,
                can_compact=True,
                can_attach=True,
                can_restart_while_running=True,
                has_context_meter=True,
            ),
        ),
        (
            Harness.CLAUDE_CODE,
            HarnessCapabilities(
                can_fork=True,
                can_compact=False,
                can_attach=False,
                can_restart_while_running=True,
                has_context_meter=False,
            ),
        ),
        (
            Harness.CODEX,
            HarnessCapabilities(
                can_fork=True,
                can_compact=False,
                can_attach=False,
                can_restart_while_running=True,
                has_context_meter=False,
            ),
        ),
        (
            Harness.ANTIGRAVITY,
            HarnessCapabilities(
                can_fork=False,
                can_compact=False,
                can_attach=False,
                can_restart_while_running=True,
                has_context_meter=False,
            ),
        ),
    ],
)
def test_harness_capabilities_matrix(harness: Harness, expected: HarnessCapabilities) -> None:
    assert harness_capabilities(harness) == expected
    assert harness_capabilities(harness.value) == expected


def test_harness_capabilities_defaults_none_and_rejects_unknown() -> None:
    assert harness_capabilities(None) == HARNESS_CAPABILITIES[Harness.MEIVA]
    with pytest.raises(ValueError, match="unknown harness"):
        harness_capabilities("unknown")


def test_harness_adapter_facts_cover_every_harness() -> None:
    assert set(HARNESS_ADAPTER_FACTS) == set(Harness)
    assert (
        frozenset({Harness.MEIVA, Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY})
        == LAUNCHABLE_HARNESSES
    )


@pytest.mark.parametrize(
    ("harness", "kind", "launchable", "expected_source_host_rule"),
    [
        (Harness.MEIVA, HarnessAdapterKind.BUILT_IN, True, False),
        (Harness.CLAUDE_CODE, HarnessAdapterKind.EXTERNAL_CLI, True, True),
        (Harness.CODEX, HarnessAdapterKind.EXTERNAL_CLI, True, True),
        (Harness.ANTIGRAVITY, HarnessAdapterKind.EXTERNAL_CLI, True, False),
    ],
)
def test_harness_adapter_fact_matrix(
    harness: Harness,
    kind: HarnessAdapterKind,
    launchable: bool,
    expected_source_host_rule: bool,
) -> None:
    assert harness_adapter_facts(harness) == HarnessAdapterFacts(kind=kind, launchable=launchable)
    assert harness_adapter_facts(harness.value) == harness_adapter_facts(harness)
    assert is_built_in(harness) is (kind is HarnessAdapterKind.BUILT_IN)
    assert (
        kind is HarnessAdapterKind.EXTERNAL_CLI and harness_capabilities(harness).can_fork
    ) is expected_source_host_rule


def test_harness_adapter_facts_select_the_adapter_and_its_contract() -> None:
    assert harness_adapter_facts(None) == HARNESS_ADAPTER_FACTS[Harness.MEIVA]
    assert is_built_in(None) is False
    assert harness_adapter_facts("claude_code") == HARNESS_ADAPTER_FACTS[Harness.CLAUDE_CODE]
    with pytest.raises(ValueError, match="unknown harness"):
        harness_adapter_facts("unknown")


def test_unknown_harness_capabilities_deny_every_feature() -> None:
    assert (
        HarnessCapabilities(
            can_fork=False,
            can_compact=False,
            can_attach=False,
            can_restart_while_running=False,
            has_context_meter=False,
        )
        == UNKNOWN_HARNESS_CAPABILITIES
    )
    assert isinstance(HARNESS_ADAPTER_FACTS[Harness.MEIVA], HarnessAdapterFacts)
