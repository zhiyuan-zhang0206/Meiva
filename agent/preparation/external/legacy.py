# meiva:link agent/preparation/external/README.md

from pathlib import Path

from pydantic import BaseModel, Field, JsonValue

from base.agents.incarnation.write_lease import lock_owner
from base.api_contracts.agent_contract import Harness
from base.api_contracts.preparation import HookState
from base.db.protocols import AsyncConnectionLike

from .model import State
from .store import Store, active_preparation_epoch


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
    agent_id: int = Field(gt=0)
    epoch: int = Field(ge=0)
    checkpoint_id: str = Field(min_length=1)
    compact_version: int = Field(ge=0)
    memory: LegacyMemory | None = None
    panel: LegacyPanel | None = None
    skills: LegacySkills | None = None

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
        return State(self.compact_version, tuple(hooks), self.checkpoint_id)


async def import_legacy_preparation(
    conn: AsyncConnectionLike, seed: LegacyPreparationSeed, *, journal_root: Path
) -> bool:
    row = await lock_owner(conn, seed.agent_id)
    if row is None or row.status != "terminated" or row.lease_id is not None:
        raise ValueError(
            "legacy preparation import requires a terminated agent with no active writer"
        )
    if Harness(row.harness) is Harness.MEIVA:
        raise ValueError("legacy preparation import requires an External agent")
    epoch, expanded = await active_preparation_epoch(conn, seed.agent_id)
    if not expanded or epoch != seed.epoch:
        raise ValueError("legacy preparation seed requires the current expanded External epoch")
    store = Store(conn, agent_id=seed.agent_id, epoch=epoch, postgres=True, local=journal_root)
    state = await store.state()
    incoming = seed.state()
    if state.imported_from == seed.checkpoint_id:
        if state != incoming:
            raise ValueError("legacy preparation checkpoint contents disagree with its receipt")
        return False
    if state != State():
        raise ValueError("legacy preparation cannot replace an existing preparation state")
    await store.write_state(incoming)
    return True
