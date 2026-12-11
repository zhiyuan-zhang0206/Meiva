# meiva:link agent/preparation/external/README.md

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

import psycopg

from base.agents.incarnation.write_lease import lock_owner
from base.agents.recovery.breaker import HALT_REASON_PREPARATION_IMPORT
from base.api_contracts.agent_contract import Harness
from base.db.rows import aquery_one
from base.lm.harness.registration import RegistrationStore
from base.lm.harness.registry import FileSessionRegistry
from base.paths import (
    external_preparation_journal_dir,
    harness_registrations_dir,
    harness_sessions_dir,
)

from .legacy import HaltedRuntime, LegacyPreparationSeed, import_legacy_preparation
from .store import PreparationJournal, Store, active_preparation_epoch, sample_preparation_journal

type CheckpointSeedReader = Callable[
    [psycopg.AsyncConnection, LegacyPreparationSeed], Awaitable[LegacyPreparationSeed]
]


@dataclass(frozen=True)
class _CheckpointHead:
    checkpoint_id: str


async def _latest_checkpoint(conn: psycopg.AsyncConnection, agent_id: int) -> str | None:
    row = await aquery_one(
        conn,
        _CheckpointHead,
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s AND checkpoint_ns='' "
        "ORDER BY checkpoint_id DESC LIMIT 1",
        (str(agent_id),),
    )
    return None if row is None else row.checkpoint_id


async def _provider_absent(
    conn: psycopg.AsyncConnection, home: Path, agent_id: int, harness: str
) -> bool:
    registry = FileSessionRegistry(harness_sessions_dir(home=home))
    cursor = await conn.execute(
        "SELECT session_id FROM agent_harness_epochs WHERE agent_id=%s AND ended_at IS NULL",
        (agent_id,),
    )
    current = await cursor.fetchone()
    return (current is None or current[0] is None) and registry.load(
        agent_id, harness=harness
    ) is None


@dataclass(frozen=True)
class FrozenPreparation:
    seed: LegacyPreparationSeed
    journal: PreparationJournal
    machine: str
    harness: Harness
    home: Path
    halted: HaltedRuntime | None


@dataclass(frozen=True)
class _Owner:
    status: str
    write_lease_id: UUID | None
    harness: str
    machine: str
    last_permanent_reject_reason: str | None
    recovery_halted_at: datetime | None


def _require_retired_provider(home: Path, agent_id: int) -> None:
    registrations = RegistrationStore(harness_registrations_dir(home=home))
    if registrations.read(agent_id) is not None:
        raise ValueError("provider registration still exists on the current runner")


def _sample_halt(
    owner: _Owner, home: Path, agent_id: int, *, repair_on: str | None, sql_store: bool
) -> HaltedRuntime | None:
    if repair_on is None:
        if owner.write_lease_id is not None:
            raise ValueError("the idle agent still has a write lease; use the halted repair mode")
        return None
    if (
        not sql_store
        or owner.machine != repair_on
        or owner.last_permanent_reject_reason != HALT_REASON_PREPARATION_IMPORT
        or owner.recovery_halted_at is None
    ):
        raise ValueError("repair requires a durable preparation halt on the current runner")
    _require_retired_provider(home, agent_id)
    return HaltedRuntime(owner.write_lease_id, owner.recovery_halted_at)


async def _has_activation_source(
    store: Store, conn: psycopg.AsyncConnection, home: Path, harness: Harness
) -> bool:
    state = await store.state()
    if (
        state.activation is not None
        or state.imported_from is not None
        or await store.birth_recorded()
        or await store.previous_state() is not None
    ):
        return True
    return await store.first_provider_epoch(harness.value) and await _provider_absent(
        conn, home, store.agent_id, harness.value
    )


async def sample_frozen_preparation(
    conn: psycopg.AsyncConnection,
    home: Path,
    agent_id: int,
    *,
    read_checkpoint: CheckpointSeedReader,
    transfer_target: str | None = None,
    repair_halted_on: str | None = None,
) -> FrozenPreparation | None:
    async with conn.transaction():
        _ = await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        owner = await aquery_one(
            conn,
            _Owner,
            "SELECT status, write_lease_id, harness, machine, last_permanent_reject_reason, "
            "recovery_halted_at FROM agents_meta WHERE id=%s",
            (agent_id,),
        )
        if owner is None:
            raise ValueError(f"agent {agent_id} does not exist")
        if transfer_target is not None and owner.machine != transfer_target:
            raise ValueError("agent placement changed before importing preparation")
        harness = Harness(owner.harness)
        if harness is Harness.MEIVA:
            if transfer_target is not None:
                return None
            raise ValueError("legacy preparation export requires an External agent")
        if owner.status != "idling":
            raise ValueError("external preparation import requires an idle agent")
        epoch, expanded = await active_preparation_epoch(conn, agent_id)
        halted = _sample_halt(owner, home, agent_id, repair_on=repair_halted_on, sql_store=expanded)
        journal = await sample_preparation_journal(
            external_preparation_journal_dir(home=home), agent_id, epoch, history=True
        )
        store = Store(conn, postgres=expanded, journal=journal)
        if transfer_target is not None and await _has_activation_source(store, conn, home, harness):
            return None
        checkpoint = await _latest_checkpoint(conn, agent_id)
        if transfer_target is not None and checkpoint is None:
            raise ValueError("legacy transfer requires a verified frozen checkpoint before launch")
        seed = LegacyPreparationSeed(
            agent_id=agent_id, epoch=epoch, checkpoint_id=checkpoint, compact_version=0
        )
        if checkpoint is not None:
            seed = await read_checkpoint(conn, seed)
        elif halted is not None:
            raise ValueError("halted preparation repair requires a readable frozen checkpoint")
        elif not await _provider_absent(conn, home, agent_id, harness.value):
            raise ValueError("the agent has a provider record without a verified preparation seed")
        return FrozenPreparation(seed, journal, owner.machine, harness, home, halted)


async def install_frozen_seed(conn: psycopg.AsyncConnection, frozen: FrozenPreparation) -> bool:
    seed = frozen.seed
    lease = frozen.halted.lease_id if frozen.halted is not None else None
    async with conn.transaction():
        owner = await lock_owner(conn, seed.agent_id)
        if (
            owner is None
            or owner.status != "idling"
            or owner.lease_id != lease
            or owner.machine != frozen.machine
            or owner.harness != frozen.harness
        ):
            raise ValueError("agent ownership changed after sampling its preparation")
        if frozen.halted is not None:
            _require_retired_provider(frozen.home, seed.agent_id)
        if await _latest_checkpoint(conn, seed.agent_id) != seed.checkpoint_id:
            raise ValueError("the seed does not name the current frozen checkpoint")
        if seed.checkpoint_id is None and not await _provider_absent(
            conn, frozen.home, seed.agent_id, frozen.harness.value
        ):
            raise ValueError("the agent has a provider record without a verified preparation seed")
        return await import_legacy_preparation(
            conn, seed, journal=frozen.journal, halted=frozen.halted
        )
