# meiva:link meiva_meta_harness/agent_host/lifecycle/docs/host-registry.md
"""Typed access to the host.db Agent registry."""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from meiva_meta_harness.storage.schemas.host import HOST_DB

from ..config import AgentConfig, Move
from ..host_db import ensure_host_db
from ..host_db.fleet_aliases import record_in
from ..registry_store import (
    RegistryConflictError,
    RegistryRow,
    TransferVerdict,
    decide_transfer,
    import_marker,
    mark_imported,
    registry_database,
    stored_entries,
    stored_entry,
    transfer_verdict,
    upsert_rows,
)


def agent_row(entry: AgentConfig) -> RegistryRow:
    return RegistryRow(
        agent=str(entry.agent),
        runner=entry.runner,
        entry_json=entry.model_dump_json(exclude_unset=True, exclude={"runner"}),
    )


class HostRegistry:
    """The write side of one home's host.db Agent registry; every write is one transaction."""

    def __init__(
        self,
        home: Path,
        *,
        darwin: bool,
        now: Callable[[], datetime],
        timeout_s: float = 5.0,
    ) -> None:
        self.home, self.darwin, self.timeout_s = home, darwin, timeout_s
        self._now = now
        self._ready = False

    @property
    def database(self) -> Path:
        return registry_database(self.home)

    def recorded_at(self) -> str:
        return self._now().isoformat()

    @contextmanager
    def write(self) -> Generator[Connection]:
        if not self._ready:
            _ = ensure_host_db(self.database.parent, darwin=self.darwin, timeout_s=self.timeout_s)
            self._ready = True
        with HOST_DB.write(self.database, darwin=self.darwin, timeout_s=self.timeout_s) as conn:
            yield conn

    def seed(self, *, source_sha256: str, agents: Sequence[AgentConfig] = ()) -> None:
        """Create this home's Agent registry once, for a fresh node.

        Existing hosts already carry the registry and its marker, so a second seed fails fast.
        """
        with self.write() as conn:
            if import_marker(conn) is not None:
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
        with self.write() as conn:
            body = stored_entry(conn, str(agent))
            if body is None:
                raise RegistryConflictError(f"agent {agent} is not on this host")
            data = AgentConfig.model_validate_json(body).model_dump(
                exclude_unset=True, exclude={"moving"}
            )
            if move is not None:
                data["moving"] = move
            _ = upsert_rows(conn, (agent_row(AgentConfig.model_validate(data)),))

    def set_nested_under(self, agent: UUID, nested_under: UUID | None) -> AgentConfig:
        """Put `agent` under another Agent, or with None back where it was born."""
        with self.write() as conn:
            body = stored_entry(conn, str(agent))
            if body is None:
                raise RegistryConflictError(f"agent {agent} is not on this host")
            data = AgentConfig.model_validate_json(body).model_dump(
                exclude_unset=True, exclude={"nested_under"}
            )
            if nested_under is not None:
                data["nested_under"] = nested_under
            entry = AgentConfig.model_validate(data)
            _ = upsert_rows(conn, (agent_row(entry),))
        return entry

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

    def update_model(
        self,
        agent: UUID,
        *,
        model: str | None,
        reasoning_effort: str | None,
    ) -> tuple[bool, str | None, str | None] | None:
        """Persist observed model and effort onto a local Agent registry row.

        Returns `(persisted, effective_model, effective_effort)`, or `None` when `agent`
        is not on this host.
        """
        if model is None and reasoning_effort is None:
            return None
        if not self.database.is_file():
            return None
        with self.write() as conn:
            body = stored_entry(conn, str(agent))
            if body is None:
                return None
            entry = AgentConfig.model_validate_json(body)
            target_model = model if model is not None else entry.model
            target_effort = reasoning_effort
            if (entry.model, entry.reasoning_effort) == (target_model, target_effort):
                return False, entry.model, entry.reasoning_effort
            updated = AgentConfig.model_validate(
                {
                    **entry.model_dump(exclude_unset=True),
                    "model": target_model,
                    "reasoning_effort": target_effort,
                }
            )
            _ = upsert_rows(conn, (agent_row(updated),))
            return True, updated.model, updated.reasoning_effort
