"""A real `HostCapabilityService` over a temporary host.db, with recorded routing."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from services.agent_runner.agent_host.invocation.host_runtime.capabilities.service import (
    CapabilityRouting,
    HostCapabilityService,
    MemoryAccess,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import ManagedBirthFacts
from services.agent_runner.agent_host.invocation.host_runtime.host_db import (
    ExternalAgentRecord,
    ExternalAgentStore,
    ExternalScheduleStore,
    ensure_host_db,
    host_db_connection,
)

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
ROOT = UUID("0190a000-0000-7000-8000-000000000001")
CHILD = UUID("0190a000-0000-7000-8000-000000000002")
GRANDCHILD = UUID("0190a000-0000-7000-8000-000000000003")
ALIASES = {ROOT: 405, CHILD: 406, GRANDCHILD: 407}


@dataclass
class RecordedAgents:
    sent: list[tuple[str, str, str | None]] = field(
        default_factory=list[tuple[str, str, str | None]]
    )
    refuse: bool = False

    def resolve(self, target: int | str) -> ExternalAgentRecord | UUID | None:
        if isinstance(target, int):
            return next((agent for agent, alias in ALIASES.items() if alias == target), None)
        return UUID(target)

    async def send(
        self, to: int | str, content: str, *, from_agent_uuid: str | None, operation_key: str
    ) -> dict[str, object]:
        del operation_key
        if self.refuse:
            raise RuntimeError("target host unreachable")
        self.sent.append((str(to), content, from_agent_uuid))
        return {"delivered": True}


@dataclass
class CapabilityHost:
    service: HostCapabilityService
    agents: RecordedAgents
    db: Path


def capability_host(tmp_path: Path, *, memory: MemoryAccess | None = None) -> CapabilityHost:
    db = ensure_host_db(tmp_path / "state")
    agents = RecordedAgents()

    def open_db(*, read_only: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(db, read_only=read_only)

    service = HostCapabilityService(
        open_db=open_db,
        clock=lambda: NOW,
        now_iso=lambda: "2026-12-17T12:00:00Z",
        local_node="mini",
        agents=ExternalAgentStore(),
        schedules=ExternalScheduleStore(),
        routing=CapabilityRouting(
            agents.resolve,
            ALIASES.get,
            lambda: [{"id": 9001, "source": "machine"}],
            agents.send,
        ),
        memory=MemoryAccess(None) if memory is None else memory,
        births={
            CHILD: ManagedBirthFacts(receipt="a" * 64, parent=ROOT, alias=406, label="lead"),
            GRANDCHILD: ManagedBirthFacts(receipt="b" * 64, parent=CHILD, alias=407),
        },
        local_agents={ROOT, CHILD},
    )
    return CapabilityHost(service, agents, db)
