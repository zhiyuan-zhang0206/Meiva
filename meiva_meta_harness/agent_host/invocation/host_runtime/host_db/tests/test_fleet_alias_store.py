"""One host's alias table: what it holds, refuses and forgets."""

from pathlib import Path
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    CLAIM_TTL_S,
    FleetAliasStore,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT

_THIRD = UUID("0190a000-0000-7000-8000-0000000000f3")


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _store(tmp_path: Path, clock: _Clock) -> FleetAliasStore:
    database = ensure_host_db(tmp_path / "state")
    return FleetAliasStore(database, "mini", darwin=False, timeout_s=5, clock=clock)


def test_a_reservation_names_nobody_and_blocks_both_its_alias_and_its_agent(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, _Clock())

    assert store.reserve(AGENT, 1, "a")
    assert store.alias(AGENT) is None and store.agent(1) is None
    assert not store.reserve(OTHER_AGENT, 1, "b")
    assert not store.reserve(AGENT, 2, "b")
    assert store.settle("a")
    assert store.alias(AGENT) == 1 and store.agent(1) == AGENT
    assert not store.reserve(OTHER_AGENT, 1, "b")


def test_a_released_or_old_reservation_gives_way_and_cannot_settle(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock)

    assert store.reserve(AGENT, 1, "released")
    store.release("released")
    assert not store.settle("released")
    assert store.reserve(AGENT, 1, "old")
    clock.now += CLAIM_TTL_S
    assert store.reserve(OTHER_AGENT, 1, "new")
    assert not store.settle("old")
    assert store.settle("new")
    assert store.agent(1) == OTHER_AGENT


def test_a_settled_alias_replaces_reservations_and_is_never_changed(tmp_path: Path) -> None:
    store = _store(tmp_path, _Clock())
    assert store.reserve(OTHER_AGENT, 1, "losing")

    store.record({AGENT: 1})
    assert not store.settle("losing")
    # A table edited by hand is the only source of a conflict; this host keeps its own.
    store.record({AGENT: 2, _THIRD: 1})
    assert store.snapshot() == ({AGENT: 1}, {})
    reopened = _store(tmp_path, _Clock())
    assert reopened.alias(AGENT) == 1
