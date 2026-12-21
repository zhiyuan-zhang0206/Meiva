# meiva:link meiva_meta_harness/agent_host/lifecycle/docs/host-registry.md
"""Typed access to the host.db Agent registry: Agent rows and routes."""

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from meiva_meta_harness.storage.schemas.host import HOST_DB

from ..config import (
    AgentConfig,
    RouteConfig,
)
from ..host_db import ensure_host_db
from ..registry_store import (
    RegistryConflictError,
    RegistryKind,
    RegistryRow,
    entries_of_kind,
    import_marker,
    mark_imported,
    registry_database,
    replace_documents,
    stored_entry,
    upsert_rows,
)

type AgentKind = Literal["configured", "managed"]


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
        with HOST_DB.write(self.database, darwin=self.darwin, timeout_s=self.timeout_s) as conn:
            yield conn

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
            self.register_in(conn, entry, kind)

    def register_in(self, conn: Connection, entry: AgentConfig, kind: AgentKind) -> None:
        prior = stored_entry(conn, str(entry.agent))
        if prior is not None:
            prior_kind, prior_body = prior
            if prior_kind == "route":
                raise RegistryConflictError("the birth identity is registered as a remote route")
            if AgentConfig.model_validate_json(prior_body) != entry:
                raise RegistryConflictError("birth identity is already configured differently")
        _ = upsert_rows(conn, (agent_row(entry, kind),), recorded_at=self.recorded_at())

    def managed_children(self) -> tuple[AgentConfig, ...]:
        if not self.database.is_file():
            return ()
        with self.write() as conn:
            bodies = entries_of_kind(conn, "managed")
        return tuple(AgentConfig.model_validate_json(body) for body in bodies)

    def update_model(
        self,
        agent: UUID,
        *,
        model: str | None,
        reasoning_effort: str | None,
    ) -> tuple[bool, str | None, str | None] | None:
        """Persist observed model and effort onto a local Agent registry row.

        Returns `(persisted, effective_model, effective_effort)`, or `None` when no
        local (`configured` or `managed`) registry row exists for `agent`.
        """
        if model is None and reasoning_effort is None:
            return None
        if not self.database.is_file():
            return None
        with self.write() as conn:
            found = stored_entry(conn, str(agent))
            if found is None:
                return None
            kind, body = found
            if kind == "route":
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
            _ = upsert_rows(conn, (agent_row(updated, kind),), recorded_at=self.recorded_at())
            return True, updated.model, updated.reasoning_effort


def _agent_kind(kind: RegistryKind) -> AgentKind:
    if kind == "route":
        raise RegistryConflictError("the birth identity is registered as a remote route")
    return kind
