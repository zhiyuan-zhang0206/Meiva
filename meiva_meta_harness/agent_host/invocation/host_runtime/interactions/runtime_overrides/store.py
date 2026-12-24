"""What each Agent of this Host runs on, and the change of it that is not over."""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Literal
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
from meiva_meta_harness.storage.schemas.runtime_changes import RUNTIME_CHANGES_DB
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB

from ...capabilities.user.contracts import (
    HarnessTransition,
    PendingRuntime,
    RuntimePin,
    StoredRuntimePin,
)
from ...config import AgentConfig, NodeConfig, StrictJSON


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


# A self-restart that waited when its Host was still on a release that kept it next to the pin.
class _QueuedRestart(StrictJSON):
    target: RuntimePin
    transition: HarnessTransition


class _QueuedRuntime(StrictJSON):
    pin: StoredRuntimePin | None
    restart: _QueuedRestart

    def change(self) -> PendingRuntime:
        transition = self.restart.transition
        return PendingRuntime(
            revision=transition.decided_at.isoformat(),
            target=self.restart.target,
            transition=transition,
            handing_over=True,
        )


_STORED_PIN: TypeAdapter[StoredRuntimePin | _QueuedRuntime] = TypeAdapter(
    StoredRuntimePin | _QueuedRuntime
)
# `null` stands for the birth settings.
_PIN: TypeAdapter[StoredRuntimePin | None] = TypeAdapter(StoredRuntimePin | None)
_CHANGE_ROWS = TypeAdapter(list[tuple[str, str, str, str | None, str | None]])


class RuntimeConflictError(ValueError): ...


def _stored(pin: StoredRuntimePin | None) -> str | None:
    return None if pin is None else pin.model_dump_json()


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
        self.changes = node.host_db.with_name("runtime-changes.sqlite3")
        with node.commit_gate:
            RUNTIME_OVERRIDES_DB.ensure(self.database, darwin=node.darwin, timeout_s=node.timeout_s)
            RUNTIME_CHANGES_DB.ensure(self.changes, darwin=node.darwin, timeout_s=node.timeout_s)
        self.saved: dict[UUID, SavedRuntime] = {}
        self.running: Callable[[UUID], bool] | None = None

    def load(self) -> None:
        node = self.writes.node
        with (
            node.commit_gate,
            RUNTIME_OVERRIDES_DB.read(self.database, timeout_s=node.timeout_s) as conn,
        ):
            cursor = conn.execute("SELECT agent, pin, switched FROM host_runtime_overrides")
            rows = TypeAdapter(list[tuple[str, str | None, int]]).validate_python(
                object_of(cursor.fetchall), strict=True
            )
        with (
            node.commit_gate,
            RUNTIME_CHANGES_DB.read(self.changes, timeout_s=node.timeout_s) as conn,
        ):
            cursor = conn.execute(
                "SELECT agent, change, replaces, becomes, refused FROM host_runtime_changes"
            )
            changes = _CHANGE_ROWS.validate_python(object_of(cursor.fetchall), strict=True)
        for agent, text, switched in rows:
            self.saved[UUID(agent)] = self._read(UUID(agent), text, switched=bool(switched))
        for agent, text, replaces, becomes, refused in changes:
            self._take_up(UUID(agent), text, replaces, becomes, refused)

    def _read(self, agent: UUID, text: str | None, *, switched: bool) -> SavedRuntime:
        """The settings an Agent has; a self-restart queued next to them moves to its own file."""
        stored = None if text is None else _STORED_PIN.validate_json(text)
        if not isinstance(stored, _QueuedRuntime):
            return SavedRuntime(stored, switched)
        change = stored.change()
        self._write_change(agent, change, replaces=stored.pin)
        self._write_pin(agent, stored.pin, switched=switched)
        return SavedRuntime(stored.pin, switched, OpenChange(change))

    # meiva:note
    # What became of a change when the last Host ended. A refusal is final. Otherwise the settings the
    # Agent has decide: those the change was to bring, so it was made and only its row is left over;
    # those it was asked for on top of, so it still waits; others, so the Agent was configured by a Host
    # on an older release meanwhile, and that was the later word.
    def _take_up(
        self, agent: UUID, text: str, replaces: str, becomes: str | None, refused: str | None
    ) -> None:
        saved = self.saved.get(agent, SavedRuntime(None, switched=False))
        if saved.change is not None:
            return
        try:
            change = PendingRuntime.model_validate_json(text)
            before = _PIN.validate_json(replaces)
            after = None if becomes is None else (_PIN.validate_json(becomes),)
        except ValidationError:
            # A later release wrote it. The Host and the Agent do without it.
            logger.error("The waiting change of Agent {} cannot be read by this release", agent)
            return
        self.saved[agent] = replace(saved, change=OpenChange(change, refused))
        if refused is not None:
            return
        if after == (saved.pin,):
            self.settle(agent)
        elif saved.pin != before:
            self.refuse(agent, "You were configured again after they were saved.")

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
        self._discard(agent)
        saved = self._read(agent, text, switched=switched)
        self._write_pin(agent, saved.pin, switched=switched)
        self.saved[agent] = saved

    def forget(self, agent: UUID) -> None:
        self._discard(agent)
        self._write_pin(agent, None, switched=False)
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
        """Keep a change until the turn ends, in place of one that is not over."""
        self.writes.require_not_moving(agent)
        saved = self.saved.get(agent, SavedRuntime(None, switched=False))
        self._write_change(agent, change, replaces=saved.pin)
        self.saved[agent] = replace(saved, change=OpenChange(change))

    def refuse(self, agent: UUID, reason: str) -> None:
        """Decide that the change that waits is not made. It is over once the Agent was told."""
        saved = self.saved[agent]
        if saved.change is None:
            raise ValueError(f"No change of Agent {agent} waits")
        self._mark(agent, "refused", reason)
        self.saved[agent] = replace(saved, change=replace(saved.change, refused=reason))

    def settle(self, agent: UUID) -> None:
        """Nothing is left to do for the change."""
        self._discard(agent)
        self.saved[agent] = replace(self.saved[agent], change=None)

    # meiva:note
    # Set what an Agent runs on; a change that waits is made by this. The write of the pin alone
    # decides whether it happened. The row says before what the pin is going to be, so that a row which
    # is left over is known as one, and an older one is gone before the settings can come back to those
    # it was asked for on top of. A refusal the Agent was not told of yet stays.
    def save(self, agent: UUID, pin: StoredRuntimePin | None, *, switched: bool) -> None:
        self.writes.require_not_moving(agent)
        previous = self.saved.get(agent, SavedRuntime(None, switched=False))
        switched = switched or previous.switched
        made = self.waiting(agent) is not None
        if made:
            self._mark(agent, "becomes", _PIN.dump_json(pin).decode())
        elif previous.change is None:
            self._discard(agent)
        self._write_pin(agent, pin, switched=switched)
        self.saved[agent] = SavedRuntime(pin, switched, None if made else previous.change)
        if made:
            try:
                self._discard(agent)
            except (OSError, SQLiteError):
                logger.opt(exception=True).warning(
                    "The change of Agent {} was made; its row is left over", agent
                )

    def _write_changes(self) -> AbstractContextManager[Connection]:
        node = self.writes.node
        return RUNTIME_CHANGES_DB.write(self.changes, darwin=node.darwin, timeout_s=node.timeout_s)

    def _write_change(
        self, agent: UUID, change: PendingRuntime, *, replaces: StoredRuntimePin | None
    ) -> None:
        with self.writes.node.commit_gate, self._write_changes() as conn:
            _ = conn.execute(
                "INSERT INTO host_runtime_changes (agent, change, replaces) VALUES (?, ?, ?) "
                "ON CONFLICT(agent) DO UPDATE SET change = excluded.change, "
                "replaces = excluded.replaces, becomes = NULL, refused = NULL",
                (str(agent), change.model_dump_json(), _PIN.dump_json(replaces).decode()),
            )

    def _mark(self, agent: UUID, column: Literal["becomes", "refused"], value: str) -> None:
        with self.writes.node.commit_gate, self._write_changes() as conn:
            _ = conn.execute(
                f"UPDATE host_runtime_changes SET {column} = ? WHERE agent = ?",  # noqa: S608
                (value, str(agent)),
            )

    def _discard(self, agent: UUID) -> None:
        with self.writes.node.commit_gate, self._write_changes() as conn:
            _ = conn.execute("DELETE FROM host_runtime_changes WHERE agent = ?", (str(agent),))

    def _write_pin(self, agent: UUID, pin: StoredRuntimePin | None, *, switched: bool) -> None:
        with self.writes.node.commit_gate, self._write() as conn:
            if pin is None and not switched:
                _ = conn.execute(
                    "DELETE FROM host_runtime_overrides WHERE agent = ?", (str(agent),)
                )
            else:
                _ = conn.execute(
                    """
                    INSERT INTO host_runtime_overrides (agent, pin, switched) VALUES (?, ?, ?)
                    ON CONFLICT(agent) DO UPDATE SET pin = excluded.pin, switched = excluded.switched
                """,
                    (str(agent), _stored(pin), int(switched)),
                )
