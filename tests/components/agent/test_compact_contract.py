"""Contract: the compaction triggers point at the meiva.self.compact contract in meiva_builtins/commands/compact.md."""

import pytest

from meiva.support.context.extensions import EMPTY
from meiva_harness.agent.graph.hooks.compact import COMPACTION_INSTRUCTION
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.state import AgentState


@pytest.fixture
def meiva_compact_loaded():
    """Compact is built-in. The wrapper function lives in
    meiva_harness.agent.graph.hooks.compact; state fields are on BaseAgentState. Returns
    (state_cls, wrap_fn) for tests to call.
    """
    from meiva_harness.agent.graph.hooks.compact import compact_reminder
    from meiva_harness.agent.state import build_agent_state

    return build_agent_state(EMPTY), compact_reminder


def test_compact_triggers_point_at_the_contract(
    meiva_compact_loaded: tuple[type[AgentState], Hook],
) -> None:
    """Each compaction trigger (forced/auto instruction, the reminder nudge, the
    /compact command) names the `meiva.self.compact` contract. Forced compaction
    appends the SDK-owned text; other triggers can discover it on demand."""
    from base.paths import repo_root
    from meiva_harness.agent.graph.hooks import compact as _p

    compact_md = (repo_root() / "meiva_builtins" / "commands" / "compact.md").read_text(
        encoding="utf-8"
    )
    assert "meiva.self.compact" in COMPACTION_INSTRUCTION
    assert "meiva.self.compact" in _p.COMPACT_REMINDER_NOTE
    assert "meiva.self.compact" in compact_md
