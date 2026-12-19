# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-registry.md
"""Typed access to the host.db Agent registry: Agent rows, routes and birth reservations."""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from base.api_contracts.agent_contract import Harness
from base.db.sqlite.write import write_transaction

from ..config import (
    AgentConfig,
    HexKey,
    ManagedBirthFacts,
    RouteConfig,
    StrictJSON,
)
from ..host_db import ensure_host_db
from ..registry_store import (
    RegistryConflictError,
    RegistryKind,
    RegistryRow,
    entries_of_kind,
    import_marker,
    mark_imported,
    read_reservation,
    registry_database,
    replace_documents,
    stored_entry,
    upsert_rows,
    write_reservation,
)

type AgentKind = Literal["configured", "managed"]


class BirthWorkspace(StrictJSON):
    path: Path
    device: int
    inode: int


class BirthIntent(StrictJSON):
    cluster: str
    node: str
    config: Path
    workspace_root: Path
    operation_key: str
    model: Annotated[str, Field(min_length=1)] | None
    harness: Literal[Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY] | None = None
    managed: ManagedBirthFacts | None = None
    prompt: str | None = None
    profile_sha256: HexKey | None = None
    reasoning_effort: str | None = None


class BirthReservation(StrictJSON):
    intent: BirthIntent
    agent: UUID
    workspace: BirthWorkspace | None = None


def agent_row(entry: AgentConfig, kind: AgentKind) -> RegistryRow:
    facts = entry.managed_birth
    if (facts is not None) != (kind == "managed"):
        raise ValueError("Managed registry rows are exactly the Agents with managed birth facts")
    directory = entry.directory_facts
    visible = (
        facts.display_to_user
        if facts is not None
        else (True if directory is None else directory.display_to_user)
    )
    return RegistryRow(
        agent=str(entry.agent),
        kind=kind,
        status="active" if entry.activate else "inactive",
        entry_json=entry.model_dump_json(exclude_unset=True),
        parent=None if facts is None or facts.parent is None else str(facts.parent),
        harness=entry.harness.value,
        model=entry.model,
        reasoning_effort=entry.reasoning_effort,
        workspace=str(entry.workspace),
        display_to_user=visible,
        host_node=entry.host_node,
    )


def route_row(route: RouteConfig) -> RegistryRow:
    return RegistryRow(
        agent=str(route.agent),
        kind="route",
        status="remote",
        entry_json=route.model_dump_json(exclude_unset=True),
        host_node=route.host_node,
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
        with write_transaction(self.database, darwin=self.darwin, timeout_s=self.timeout_s) as conn:
            yield conn

    def reservation(self, receipt: str) -> BirthReservation | None:
        if not self.database.is_file():
            return None
        with self.write() as conn:
            body = read_reservation(conn, receipt)
        return None if body is None else BirthReservation.model_validate_json(body)

    def seed(
        self,
        *,
        source_sha256: str,
        agents: Sequence[AgentConfig] = (),
        routes: Sequence[RouteConfig] = (),
        documents: Mapping[str, str | None] | None = None,
    ) -> None:
        """Create this home's Agent registry once, for a fresh node.

        Existing hosts already carry the registry and its marker, so a second seed fails fast.
        """
        with self.write() as conn:
            if import_marker(conn) is not None:
                raise RegistryConflictError("the Agent registry is already seeded")
            recorded_at = self.recorded_at()
            rows = [
                *(agent_row(entry, "configured") for entry in agents),
                *(route_row(route) for route in routes),
            ]
            if rows:
                _ = upsert_rows(conn, rows, recorded_at=recorded_at)
            if documents:
                replace_documents(conn, documents, recorded_at=recorded_at)
            mark_imported(conn, source_sha256, recorded_at=recorded_at)

    def reserve(self, receipt: str, reservation: BirthReservation) -> None:
        with self.write() as conn:
            write_reservation(
                conn, receipt, reservation.model_dump_json(), recorded_at=self.recorded_at()
            )

    def entry(self, agent: UUID) -> tuple[AgentKind, AgentConfig] | None:
        if not self.database.is_file():
            return None
        with self.write() as conn:
            found = stored_entry(conn, str(agent))
        if found is None:
            return None
        kind, body = found
        return _agent_kind(kind), AgentConfig.model_validate_json(body)

    def register(self, entry: AgentConfig, kind: AgentKind) -> None:
        with self.write() as conn:
            prior = stored_entry(conn, str(entry.agent))
            if prior is not None and AgentConfig.model_validate_json(prior[1]) != entry:
                raise RegistryConflictError("birth identity is already configured differently")
            _ = upsert_rows(conn, (agent_row(entry, kind),), recorded_at=self.recorded_at())

    def managed_children(self) -> tuple[AgentConfig, ...]:
        if not self.database.is_file():
            return ()
        with self.write() as conn:
            bodies = entries_of_kind(conn, "managed")
        return tuple(AgentConfig.model_validate_json(body) for body in bodies)


def managed_birth_scope(home: Path) -> Path:
    """The scope every managed birth reservation names; once the managed-births file path."""
    return home / "state" / "managed-chat-births.json"


def _agent_kind(kind: RegistryKind) -> AgentKind:
    if kind == "route":
        raise RegistryConflictError("the birth identity is registered as a remote route")
    return kind
