# meiva:link agent/preparation/external/README.md

from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from base.agents.incarnation.write_lease import lock_owner
from base.agents.recovery.breaker import (
    HALT_REASON_PREPARATION_IMPORT,
    clear_preparation_import_halt,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.preparation import HookState
from base.db.protocols import AsyncConnectionLike

from .model import Activation, DiscardedCheckpointChannels, State
from .store import PreparationJournal, Store, active_preparation_epoch


class LegacyMemory(BaseModel):
    window: int = Field(ge=0)
    injected_paths: frozenset[str]


class LegacyPanel(BaseModel):
    panel_written: bool
    last_seen_compact: int = Field(ge=0)
    reminded: frozenset[str]


class LegacySkills(BaseModel):
    window: int = Field(ge=0)
    read: frozenset[str]
    prompted: frozenset[str]


class LegacyPreparationSeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: int = Field(gt=0)
    epoch: int = Field(ge=0)
    checkpoint_id: str | None = Field(min_length=1)
    compact_version: int = Field(ge=0)
    memory: LegacyMemory | None = None
    panel: LegacyPanel | None = None
    skills: LegacySkills | None = None
    has_assistant_reply: bool = False
    discarded_channels: DiscardedCheckpointChannels = Field(default_factory=dict)

    def state(self) -> State:
        hooks: list[HookState] = []
        if self.memory is not None:
            hooks.append(
                HookState(
                    "meiva_memory",
                    "passive_memory_recall",
                    1,
                    0,
                    {
                        "window": self.memory.window,
                        "injected_paths": list[JsonValue](sorted(self.memory.injected_paths)),
                    },
                )
            )
        if self.panel is not None:
            hooks.append(
                HookState(
                    "meiva_to_user",
                    "panel_limit",
                    1,
                    0,
                    {
                        "panel_written": self.panel.panel_written,
                        "last_seen_compact": self.panel.last_seen_compact,
                        "reminded": list[JsonValue](sorted(self.panel.reminded)),
                    },
                )
            )
        if self.skills is not None:
            hooks.append(
                HookState(
                    "framework",
                    "skill_recall",
                    1,
                    0,
                    {
                        "window": self.skills.window,
                        "read": list[JsonValue](sorted(self.skills.read)),
                        "prompted": list[JsonValue](sorted(self.skills.prompted)),
                    },
                )
            )
        if self.checkpoint_id is None and (
            self.compact_version or hooks or self.has_assistant_reply or self.discarded_channels
        ):
            raise ValueError("a nonempty historical preparation seed requires its checkpoint ID")
        return State(
            self.compact_version, tuple(hooks), self.checkpoint_id, self.has_assistant_reply
        )


@dataclass(frozen=True)
class HaltedRuntime:
    lease_id: UUID | None
    halted_at: datetime


async def _require_import_owner(
    conn: AsyncConnectionLike, seed: LegacyPreparationSeed, halted: HaltedRuntime | None
) -> bool:
    row = await lock_owner(conn, seed.agent_id)
    lease = halted.lease_id if halted is not None else None
    if row is None or row.status != "idling" or row.lease_id != lease:
        raise ValueError("legacy preparation import requires an idle agent with no active writer")
    if Harness(row.harness) is Harness.MEIVA:
        raise ValueError("legacy preparation import requires an External agent")
    epoch, expanded = await active_preparation_epoch(conn, seed.agent_id)
    if epoch != seed.epoch:
        raise ValueError("legacy preparation seed requires the current External epoch")
    if halted is not None:
        halt = await conn.execute(
            "SELECT 1 FROM agents_meta WHERE id=%s AND last_permanent_reject_reason=%s "
            "AND recovery_halted_at=%s",
            (seed.agent_id, HALT_REASON_PREPARATION_IMPORT, halted.halted_at),
        )
        if not expanded or await halt.fetchone() is None:
            raise ValueError("preparation repair requires the same durable halt and SQL store")
    return expanded


async def import_legacy_preparation(
    conn: AsyncConnectionLike,
    seed: LegacyPreparationSeed,
    *,
    journal: PreparationJournal,
    halted: HaltedRuntime | None = None,
) -> bool:
    if (journal.agent_id, journal.epoch) != (seed.agent_id, seed.epoch):
        raise ValueError("legacy preparation journal must match the frozen seed")
    expanded = await _require_import_owner(conn, seed, halted)
    store = Store(conn, postgres=expanded, journal=journal)
    state = await store.state()
    source_kind: Literal["checkpoint", "empty_history"] = (
        "checkpoint" if seed.checkpoint_id is not None else "empty_history"
    )
    source_id = seed.checkpoint_id or "frozen"
    incoming = seed.state()
    digest = sha256(TypeAdapter(State).dump_json(incoming)).hexdigest()
    if state.activation is not None:
        if (state.activation.source_kind, state.activation.source_id) == (source_kind, source_id):
            if (
                state.activation.source_digest != digest
                or state.activation.discarded_channels != seed.discarded_channels
            ):
                raise ValueError("legacy preparation contents disagree with its frozen receipt")
            await clear_preparation_import_halt(conn, seed.agent_id)
            return False
        raise ValueError("legacy preparation already has an activation receipt")
    if state != State() and state != incoming:
        raise ValueError("legacy preparation cannot replace an existing preparation state")
    await store.write_state(
        replace(
            incoming,
            activation=Activation(
                source_kind,
                source_id,
                await store.unresolved_attempts(),
                digest,
                discarded_channels=seed.discarded_channels,
            ),
        )
    )
    await clear_preparation_import_halt(conn, seed.agent_id)
    return True
