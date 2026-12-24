"""What each Agent of this Host runs on, and the change of it that is not over."""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from hashlib import sha256
from sqlite3 import Connection
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from base.api_contracts.agent_contract import Harness, is_built_in
from base.host.boundary.untyped import object_of
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    TurnResultLike,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
)
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB

from ...capabilities.user.contracts import PendingRuntime, StoredRuntimePin
from ...config import AgentConfig, NodeConfig


@dataclass(frozen=True, slots=True)
class OpenChange:
    """A change that is not over: it waits for the end of the turn or, once `refused` says why it is
    not made, for the Agent to be told."""

    change: PendingRuntime
    refused: str | None = None


@dataclass(frozen=True, slots=True)
class SavedRuntime:
    pin: StoredRuntimePin | None
    switched: bool
    change: OpenChange | None = None


_PIN_ROWS = TypeAdapter(list[tuple[str, str | None, int]])
_CHANGE_ROWS = TypeAdapter(list[tuple[str, str, str | None]])


class RuntimeConflictError(ValueError): ...


def _read_pin(text: str | None) -> StoredRuntimePin | None:
    return None if text is None else StoredRuntimePin.model_validate_json(text)


def _read_change(agent: str, text: str, refused: str | None) -> OpenChange:
    """A change that cannot be read is one that is refused: the Agent is told and goes on."""
    try:
        return OpenChange(PendingRuntime.model_validate_json(text), refused)
    except ValidationError:
        logger.error("The saved change of Agent {} cannot be read", agent)
        change = PendingRuntime(revision=sha256(text.encode()).hexdigest(), target=None)
        return OpenChange(change, refused or "What was saved cannot be read.")


def entry_on(config: NodeConfig, base: AgentConfig, harness: Harness) -> AgentConfig:
    if harness is base.harness:
        return base
    if config.executable_for(harness) is None:
        raise ValueError("Harness switching requires a configured executable for the target")
    return AgentConfig.model_validate(
        {
            **base.model_dump(),
            "harness": harness,
            "meiva_harness": None,
            "reasoning_effort": None,
        }
    )


class RuntimeStore:
    def __init__(
        self,
        writes: HostLocalWrites,
        config: NodeConfig,
        entries: Mapping[UUID, AgentConfig],
    ) -> None:
        """`entries` are the registry's, as they are at each reading."""
        self.writes = writes
        self.config = config
        self.entries = entries
        node = writes.node
        self.database = node.host_db.with_name("runtime-overrides.sqlite3")
        with node.commit_gate:
            RUNTIME_OVERRIDES_DB.ensure(self.database, darwin=node.darwin, timeout_s=node.timeout_s)
        self.saved: dict[UUID, SavedRuntime] = {}
        self.unreadable: dict[UUID, str] = {}
        self.running: Callable[[UUID], bool] | None = None

    def load(self) -> None:
        """Settings that cannot be read keep their Agent alone from starting (`effective`)."""
        node = self.writes.node
        with (
            node.commit_gate,
            RUNTIME_OVERRIDES_DB.read(self.database, timeout_s=node.timeout_s) as conn,
        ):
            cursor = conn.execute("SELECT agent, pin, switched FROM host_runtime_overrides")
            pins = _PIN_ROWS.validate_python(object_of(cursor.fetchall), strict=True)
            cursor = conn.execute("SELECT agent, change, refused FROM host_runtime_changes")
            changes = _CHANGE_ROWS.validate_python(object_of(cursor.fetchall), strict=True)
        for agent, text, switched in pins:
            try:
                self.saved[UUID(agent)] = SavedRuntime(_read_pin(text), bool(switched))
            except ValidationError as error:
                self.unreadable[UUID(agent)] = f"its saved settings cannot be read: {error}"
        for agent, text, refused in changes:
            if UUID(agent) not in self.unreadable:
                saved = self._saved(UUID(agent))
                self.saved[UUID(agent)] = replace(saved, change=_read_change(agent, text, refused))

    def row(self, agent: UUID) -> tuple[str | None, bool] | None:
        """This Agent's saved runtime as stored, for the Host it moves to."""
        node = self.writes.node
        with (
            node.commit_gate,
            RUNTIME_OVERRIDES_DB.read(self.database, timeout_s=node.timeout_s) as conn,
        ):
            cursor = conn.execute(
                "SELECT pin, switched FROM host_runtime_overrides WHERE agent = ?", (str(agent),)
            )
            rows = TypeAdapter(list[tuple[str | None, int]]).validate_python(
                object_of(cursor.fetchall), strict=True
            )
        return None if not rows else (rows[0][0], bool(rows[0][1]))

    def adopt(self, agent: UUID, row: tuple[str | None, bool] | None) -> None:
        """Take over the saved runtime an Agent had on the Host it moved from."""
        text, switched = row or (None, False)
        saved = SavedRuntime(_read_pin(text), switched)
        with self.writes.node.commit_gate:
            self._put(agent, saved)

    def forget(self, agent: UUID) -> None:
        with self.writes.node.commit_gate:
            self._put(agent, SavedRuntime(None, switched=False))
            _ = self.saved.pop(agent, None)

    def switched_agents(self) -> frozenset[UUID]:
        return frozenset(agent for agent, saved in self.saved.items() if saved.switched)

    def resume_entry(self, entry: AgentConfig) -> AgentConfig:
        """The entry on the harness its next session opens on, which its last turn may not be."""
        saved = self.saved.get(entry.agent)
        if saved is None or not saved.switched or saved.pin is None or saved.pin.harness is None:
            return entry
        if self.config.executable_for(saved.pin.harness) is None:
            # `effective` refuses this Agent alone when its runtime is prepared.
            return entry
        return entry_on(self.config, entry, saved.pin.harness)

    def previous_in(self, agent: UUID, harness: Harness) -> TurnResultLike | None:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            previous = latest_projected_turn(conn, harness=harness.value)
        return None if previous is None else previous.result

    def effective(self, agent: UUID, pin: StoredRuntimePin | None) -> AgentConfig:
        if (why := self.unreadable.get(agent)) is not None:
            # On its birth settings it might run on the wrong harness.
            raise ValueError(why)
        base = self.entries[agent]
        if pin is None:
            return base
        harness = pin.harness or base.harness
        updates = {"model": pin.model, "reasoning_effort": pin.reasoning_effort}
        if is_built_in(harness):
            return AgentConfig.model_validate(
                {
                    **base.model_dump(),
                    **updates,
                    "harness": harness,
                }
            )
        entry = entry_on(self.config, base, harness)
        return AgentConfig.model_validate({**entry.model_dump(), **updates})

    def _write(self) -> AbstractContextManager[Connection]:
        node = self.writes.node
        return RUNTIME_OVERRIDES_DB.write(
            self.database, darwin=node.darwin, timeout_s=node.timeout_s
        )

    def busy(self, agent: UUID) -> bool:
        return self.running is not None and self.running(agent)

    def require_hosted(self, agent: UUID) -> None:
        with self.writes.local_turn_transaction(agent, write=False) as (_conn, hosted):
            if hosted.runner is not Runner.HOST:
                raise RuntimeConflictError("The current session is owned by the attached client")

    def check_idle(self, agent: UUID) -> None:
        if self.busy(agent):
            raise RuntimeConflictError("Agent has a running or unresolved turn")
        self.require_hosted(agent)

    def pin(self, agent: UUID) -> StoredRuntimePin | None:
        saved = self.saved.get(agent)
        return None if saved is None else saved.pin

    def open_change(self, agent: UUID) -> OpenChange | None:
        """The change of this Agent that is not over."""
        saved = self.saved.get(agent)
        return None if saved is None else saved.change

    def waiting(self, agent: UUID) -> PendingRuntime | None:
        """The change that the Agent's next turn runs on."""
        opened = self.open_change(agent)
        return None if opened is None or opened.refused is not None else opened.change

    def queue(self, agent: UUID, change: PendingRuntime) -> None:
        """Keep a change until the turn ends, in place of the one that waits."""
        self._store(agent, replace(self._saved(agent), change=OpenChange(change)))

    def refuse(self, agent: UUID, reason: str) -> None:
        """Decide that the change that waits is not made. It is over once the Agent was told."""
        change = self.waiting(agent)
        if change is None:
            raise ValueError(f"No change of Agent {agent} waits")
        self._store(agent, replace(self._saved(agent), change=OpenChange(change, reason)))

    def settle(self, agent: UUID) -> None:
        """Nothing is left to do for the change."""
        self._store(agent, replace(self._saved(agent), change=None))

    def save(self, agent: UUID, pin: StoredRuntimePin | None, *, switched: bool) -> None:
        """Set what an Agent runs on. The change that waits is made by this."""
        self._store(agent, SavedRuntime(pin, switched or self._saved(agent).switched))

    def _saved(self, agent: UUID) -> SavedRuntime:
        return self.saved.get(agent, SavedRuntime(None, switched=False))

    # meiva:note
    # The gate is the one under which a move stops the writes of an Agent (`HostLocalWrites.pause`).
    # What the move reads in `saved` after that is therefore the last word.
    def _store(self, agent: UUID, saved: SavedRuntime) -> None:
        with self.writes.node.commit_gate:
            self.writes.require_not_moving(agent)
            self._put(agent, saved)

    def _put(self, agent: UUID, saved: SavedRuntime) -> None:
        """Replace all that is stored for an Agent, in one transaction."""
        pin, change = saved.pin, saved.change
        with self._write() as conn:
            if pin is None and not saved.switched:
                _ = conn.execute(
                    "DELETE FROM host_runtime_overrides WHERE agent = ?", (str(agent),)
                )
            else:
                _ = conn.execute(
                    "INSERT INTO host_runtime_overrides (agent, pin, switched) VALUES (?, ?, ?) "
                    "ON CONFLICT(agent) DO UPDATE SET pin = excluded.pin, switched = excluded.switched",
                    (
                        str(agent),
                        None if pin is None else pin.model_dump_json(),
                        int(saved.switched),
                    ),
                )
            if change is None:
                _ = conn.execute("DELETE FROM host_runtime_changes WHERE agent = ?", (str(agent),))
            else:
                _ = conn.execute(
                    "INSERT INTO host_runtime_changes (agent, change, refused) VALUES (?, ?, ?) "
                    "ON CONFLICT(agent) DO UPDATE SET change = excluded.change, "
                    "refused = excluded.refused",
                    (str(agent), change.change.model_dump_json(), change.refused),
                )
        self.saved[agent] = saved
