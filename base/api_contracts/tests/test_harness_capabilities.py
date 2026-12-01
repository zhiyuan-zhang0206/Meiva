from __future__ import annotations

import pytest

from base.api_contracts.agent_contract import (
    HARNESS_CAPABILITIES,
    Harness,
    HarnessCapabilities,
    harness_capabilities,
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
                has_run_timeline=True,
            ),
        ),
        (
            Harness.CLAUDE_CODE,
            HarnessCapabilities(
                can_fork=True,
                can_compact=False,
                can_attach=False,
                can_restart_while_running=False,
                has_context_meter=False,
                has_run_timeline=False,
            ),
        ),
        (
            Harness.CODEX,
            HarnessCapabilities(
                can_fork=True,
                can_compact=False,
                can_attach=False,
                can_restart_while_running=False,
                has_context_meter=False,
                has_run_timeline=False,
            ),
        ),
        (
            Harness.ANTIGRAVITY,
            HarnessCapabilities(
                can_fork=False,
                can_compact=False,
                can_attach=False,
                can_restart_while_running=False,
                has_context_meter=False,
                has_run_timeline=False,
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
