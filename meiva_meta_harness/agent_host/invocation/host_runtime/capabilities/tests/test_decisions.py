"""Pure decisions of the host capability service."""

from __future__ import annotations

from uuid import UUID

import pytest

from base.api_contracts.host.ancestor_wire import ANCESTOR_LEVELS_MAX
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.reads import (
    LocalChain,
    local_ancestor_chain,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedules.decisions import (
    ScheduleSpec,
    schedule_target,
)

_A = UUID("0190a000-0000-7000-8000-00000000000a")
_B = UUID("0190a000-0000-7000-8000-00000000000b")
_C = UUID("0190a000-0000-7000-8000-00000000000c")


def test_the_target_defaults_to_the_creator() -> None:
    spec = ScheduleSpec(name="n", trigger_kind="every", message="m", interval_seconds=60)
    assert schedule_target(spec, _A) == str(_A)
    with pytest.raises(ValueError, match="target_agent is required"):
        _ = schedule_target(spec, None)
    named = ScheduleSpec(name="n", trigger_kind="every", message="m", target=7)
    assert schedule_target(named, None) == 7


def test_the_local_chain_is_nearest_first_and_stops_at_the_hosts_edge() -> None:
    parents = {_C: _B, _B: _A}
    on_host = {_A, _B, _C}
    assert local_ancestor_chain(_C, parents=parents, on_host=on_host, levels=9) == LocalChain(
        (_C, _B, _A), None
    )
    cut = local_ancestor_chain(_C, parents=parents, on_host=on_host, levels=2)
    assert cut == LocalChain((_C, _B), None)
    edge = local_ancestor_chain(_C, parents=parents, on_host={_C, _B}, levels=9)
    assert edge == LocalChain((_C, _B), _A)
    assert local_ancestor_chain(_A, parents={}, on_host={_C}, levels=1) == LocalChain((), None)


def test_a_cycle_ends_the_walk_with_no_next() -> None:
    parents = {_C: _B, _B: _C}
    assert local_ancestor_chain(_C, parents=parents, on_host={_B, _C}, levels=9) == LocalChain(
        (_C, _B), None
    )


def test_the_walk_is_capped_at_the_wires_levels() -> None:
    chain = {UUID(int=i): UUID(int=i + 1) for i in range(1, ANCESTOR_LEVELS_MAX + 5)}
    walked = local_ancestor_chain(
        UUID(int=1), parents=chain, on_host=set(chain), levels=ANCESTOR_LEVELS_MAX + 10
    )
    assert len(walked.agents) == ANCESTOR_LEVELS_MAX
