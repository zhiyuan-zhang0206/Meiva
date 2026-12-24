"""Pure decisions of the host capability service."""

from __future__ import annotations

from uuid import UUID

import pytest

from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.decisions import (
    ScheduleSpec,
    schedule_target,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.reads import (
    ANCESTOR_CHAIN_MAX_DEPTH,
    ancestor_path,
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


def test_the_ancestor_path_is_nearest_first_and_a_corrupt_chain_raises() -> None:
    assert ancestor_path(_C, {_C: _B, _B: _A, _A: None}) == (_B, _A)
    assert ancestor_path(_A, {}) == ()
    with pytest.raises(ValueError, match="returns to"):
        _ = ancestor_path(_C, {_C: _B, _B: _C})
    long_chain = {UUID(int=i): UUID(int=i + 1) for i in range(1, ANCESTOR_CHAIN_MAX_DEPTH + 3)}
    with pytest.raises(ValueError, match="exceeds"):
        _ = ancestor_path(UUID(int=1), long_chain)
