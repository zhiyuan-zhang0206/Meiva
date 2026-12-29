# meiva:link mmhr/agent_host/lifecycle/docs/host-registry.md
"""Typed access to the host.db Agent registry."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Generator, ItemsView, Iterator, Mapping, Sequence, ValuesView
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection, OperationalError
from threading import Lock, Thread
from typing import override
from uuid import UUID

from base.paths import agent_workspace_path
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.storage.schemas.host import HOST_DB

from ..config import AgentConfig, Move
from ..host_db import ensure_host_db
from ..host_db.fleet_aliases import record_in
from ..registry_store import (
    RegistryConflictError,
    RegistryRow,
    TransferVerdict,
    decide_transfer,
    mark_imported,
    registry_database,
    seed_marker,
    stored_entries,
    stored_entry,
    transfer_verdict,
    upsert_rows,
)

_log = logging.getLogger(__name__)

_SETTLE_AGAIN_S = 1.0


class RegistryUnsettledError(OperationalError):
    """A write failed in a way that leaves open what the registry has, and it cannot be read."""


def agent_row(entry: AgentConfig) -> RegistryRow:
    return RegistryRow(
        agent=str(entry.agent),
        runner=entry.runner,
        entry_json=entry.model_dump_json(exclude_unset=True, exclude={"runner"}),
    )


class RegistryView[V](Mapping[UUID, V]):
    """What `read` gives of each entry the registry holds now, read-only. An Agent for which it
    gives None is absent."""

    def __init__(
        self,
        held: Callable[[], Mapping[UUID, AgentConfig]],
        read: Callable[[AgentConfig], V | None],
    ) -> None:
        self._held, self._read = held, read

    @override
    def __getitem__(self, agent: UUID) -> V:
        value = self._read(self._held()[agent])
        if value is None:
            raise KeyError(agent)
        return value

    def _all(self) -> dict[UUID, V]:
        return {
            agent: value
            for agent, entry in self._held().items()
            if (value := self._read(entry)) is not None
        }

    @override
    def __iter__(self) -> Iterator[UUID]:
        return iter(self._all())

    @override
    def __len__(self) -> int:
        return len(self._all())

    # From one state of the registry, though another thread writes it meanwhile.
    @override
    def items(self) -> ItemsView[UUID, V]:
        return self._all().items()

    @override
    def values(self) -> ValuesView[V]:
        return self._all().values()


# meiva:note
# The running Host has one HostRegistry, and that one holds the entries in memory. What is held only
# ever comes from the database, in one place: `write` reads all rows back in each transaction that
# changed something, and holds them once it is committed. So no write method and no caller has to
# remember to keep a copy in step. No reader opens the database or takes a lock, because many read on
# the event loop: beside a thread that parses a long record, one row took 0.4 s to read. No other
# process writes the registry of a running Host.
class HostRegistry:
    """One home's host.db Agent registry; every write is one transaction."""

    def __init__(
        self,
        home: Path,
        *,
        meiva_home: Path,
        darwin: bool,
        now: Callable[[], datetime],
        timeout_s: float = 5.0,
        changed: Callable[[], None] = lambda: None,
    ) -> None:
        """`changed` is called after each change of what is held."""
        self.home, self.meiva_home = home, meiva_home
        self.darwin, self.timeout_s = darwin, timeout_s
        self._now = now
        self._ready = False
        self._changed = changed
        self._writing = Lock()
        # Never changed in place: a reader keeps the state it took.
        self._held: dict[UUID, AgentConfig] | None = None
        self._bodies: dict[str, str] = {}
        # A COMMIT raised and the rows were not read since: they may differ from what is held.
        self._unsettled = False
        # A thread runs `_keep_settling`. It may outlive the state it was started for, when a write
        # settles that first. Changed only with `_writing`.
        self._retrying = False
        self.agents: Mapping[UUID, AgentConfig] = self.view(lambda entry: entry)
        self.workspaces: Mapping[UUID, Path] = self.view(
            # A cloud client works in no directory of this machine.
            lambda entry: (
                None
                if entry.runner is Runner.CLOUD
                else agent_workspace_path(self.meiva_home, entry.agent)
            )
        )

    def view[V](self, read: Callable[[AgentConfig], V | None]) -> Mapping[UUID, V]:
        """A reading of the entries held, once `load` ran."""
        return RegistryView(self._entries_held, read)

    def _entries_held(self) -> Mapping[UUID, AgentConfig]:
        if self._held is None:
            raise RuntimeError("the Agent registry is not loaded")
        if self._unsettled:
            raise RegistryUnsettledError(
                "whether the last write reached the Agent registry is not known yet"
            )
        return self._held

    def load(self) -> None:
        """Hold every entry in memory from now on."""
        with self._writing:
            self._install()
            with HOST_DB.read(self.database, timeout_s=self.timeout_s) as conn:
                seeded = seed_marker(conn) is not None
            if not seeded:
                raise ValueError(
                    "host.db has no Agent registry; seed the node's registry before starting "
                    "the host"
                )
            self._settle()

    def _install(self) -> None:
        if not self._ready:
            _ = ensure_host_db(
                self.database.parent,
                meiva_home=self.meiva_home,
                darwin=self.darwin,
                timeout_s=self.timeout_s,
            )
            self._ready = True

    @property
    def database(self) -> Path:
        return registry_database(self.home)

    def recorded_at(self) -> str:
        return self._now().isoformat()

    @contextmanager
    def write(self) -> Generator[Connection]:
        """One transaction. What it leaves is read and parsed before its COMMIT, so once that is done
        nothing can keep it from being held. A COMMIT that raises may have reached the file; then
        the rows say which. So does the next write, which reads them all."""
        with self._writing:
            self._install()
            after: dict[str, str] | None = None
            entries: dict[UUID, AgentConfig] = {}
            try:
                with HOST_DB.write(
                    self.database, darwin=self.darwin, timeout_s=self.timeout_s
                ) as conn:
                    yield conn
                    if self._held is not None and conn.total_changes > 0:
                        bodies = stored_entries(conn)
                        entries = self._parsed(bodies)
                        after = bodies
            except BaseException:
                if after is not None:
                    self._settle_or_retry()
                raise
            if after is not None:
                self._hold(after, entries)

    def _parsed(self, bodies: Mapping[str, str]) -> dict[UUID, AgentConfig]:
        before = self._held
        return {
            (agent := UUID(key)): before[agent]
            if before is not None and self._bodies.get(key) == body
            else AgentConfig.model_validate_json(body)
            for key, body in bodies.items()
        }

    def _hold(self, bodies: dict[str, str], entries: dict[UUID, AgentConfig]) -> None:
        before, self._held = self._held, entries
        self._bodies, self._unsettled = bodies, False
        if before is not None and entries != before:
            self._changed()

    def _settle(self) -> None:
        with HOST_DB.read(self.database, timeout_s=self.timeout_s) as conn:
            bodies = stored_entries(conn)
        self._hold(bodies, self._parsed(bodies))

    def _settle_or_retry(self) -> None:
        # First of all, so that nobody reads what may be old while the rows are read.
        self._unsettled = True
        try:
            self._settle()
        except Exception:
            # The caller learns the error of its own write.
            _log.exception("It is not known whether a write reached the Agent registry")
            if not self._retrying:
                Thread(target=self._keep_settling, name="agent-registry", daemon=True).start()
                self._retrying = True

    def _keep_settling(self) -> None:
        while True:
            time.sleep(_SETTLE_AGAIN_S)
            with self._writing:
                again = False
                try:
                    if self._unsettled:
                        self._settle()
                        _log.info("The Agent registry is read again")
                except Exception as error:
                    _log.warning("The Agent registry still cannot be read: %s", error)
                    again = True
                finally:
                    # However this thread ends, the next failure can start another.
                    self._retrying = again
                if not again:
                    return

    def seed(self, *, source_sha256: str, agents: Sequence[AgentConfig] = ()) -> None:
        """Create this home's Agent registry once, for a fresh node.

        Existing hosts already carry the registry and its marker, so a second seed fails fast.
        """
        with self.write() as conn:
            if seed_marker(conn) is not None:
                raise RegistryConflictError("the Agent registry is already seeded")
            recorded_at = self.recorded_at()
            if agents:
                _ = upsert_rows(conn, [agent_row(entry) for entry in agents])
            mark_imported(conn, source_sha256, recorded_at=recorded_at)

    def entry(self, agent: UUID) -> AgentConfig | None:
        if not self.database.is_file():
            return None
        with self.write() as conn:
            body = stored_entry(conn, str(agent))
        return None if body is None else AgentConfig.model_validate_json(body)

    def entries(self) -> tuple[AgentConfig, ...]:
        """Every Agent this home has, in registration order."""
        with self.write() as conn:
            bodies = stored_entries(conn).values()
        return tuple(AgentConfig.model_validate_json(body) for body in bodies)

    def set_moving(self, agent: UUID, move: Move | None) -> None:
        """Record, or take back, that `agent` is committed to move to another Host."""
        self._set(agent, "moving", move)

    def set_nested_under(self, agent: UUID, nested_under: UUID | None) -> None:
        """Put `agent` under another Agent, or with None back where it was born."""
        self._set(agent, "nested_under", nested_under)

    def _set(self, agent: UUID, field: str, value: object) -> None:
        with self.write() as conn:
            body = stored_entry(conn, str(agent))
            if body is None:
                raise RegistryConflictError(f"agent {agent} is not on this host")
            data = AgentConfig.model_validate_json(body).model_dump(
                exclude_unset=True, exclude={field}
            )
            if value is not None:
                data[field] = value
            _ = upsert_rows(conn, (agent_row(AgentConfig.model_validate(data)),))

    def remove(self, agent: UUID) -> None:
        """Forget an Agent that now lives on another Host."""
        with self.write() as conn:
            _ = conn.execute("DELETE FROM host_agent_registry WHERE agent_uuid = ?", (str(agent),))

    def register(self, entry: AgentConfig) -> None:
        with self.write() as conn:
            self.register_in(conn, entry)

    def transfer_verdict(self, transfer_id: str) -> TransferVerdict | None:
        with self.write() as conn:
            return transfer_verdict(conn, transfer_id)

    def accept_move(self, entry: AgentConfig, transfer_id: str, alias: int | None) -> None:
        """Register an Agent a transfer brought, with its alias, and record that this Host
        accepted the transfer."""
        with self.write() as conn:
            decide_transfer(
                conn, transfer_id, TransferVerdict.ACCEPTED, recorded_at=self.recorded_at()
            )
            self.register_in(conn, entry)
            if alias is not None:
                _ = record_in(conn, {entry.agent: alias})

    def give_up_move(self, agent: UUID, transfer_id: str) -> bool:
        """Never accept this transfer; False when it already was, or the Agent is here."""
        with self.write() as conn:
            verdict = transfer_verdict(conn, transfer_id)
            if verdict is TransferVerdict.ACCEPTED or stored_entry(conn, str(agent)) is not None:
                return False
            if verdict is None:
                decide_transfer(
                    conn, transfer_id, TransferVerdict.GIVEN_UP, recorded_at=self.recorded_at()
                )
        return True

    def register_in(self, conn: Connection, entry: AgentConfig) -> None:
        prior = stored_entry(conn, str(entry.agent))
        if prior is not None and AgentConfig.model_validate_json(prior) != entry:
            raise RegistryConflictError("birth identity is already configured differently")
        _ = upsert_rows(conn, (agent_row(entry),))

    def update_model(self, agent: UUID, model: str | None, reasoning_effort: str | None) -> bool:
        """Record the model and effort a client says it runs `agent` on. False when that is not
        new, or the Agent is not on this host."""
        if model is None and reasoning_effort is None:
            return False
        if not self.database.is_file():
            return False
        with self.write() as conn:
            body = stored_entry(conn, str(agent))
            if body is None:
                return False
            entry = AgentConfig.model_validate_json(body)
            target_model = model if model is not None else entry.model
            target_effort = reasoning_effort
            if (entry.model, entry.reasoning_effort) == (target_model, target_effort):
                return False
            updated = AgentConfig.model_validate(
                {
                    **entry.model_dump(exclude_unset=True),
                    "model": target_model,
                    "reasoning_effort": target_effort,
                }
            )
            _ = upsert_rows(conn, (agent_row(updated),))
            return True
