# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
"""Writer isolation: the provider processes that may still write an Agent's turn record.

The host records every provider CLI it opens for an Agent before the turn's input is submitted.
Before any recovery settles a turn (an operator stop, a shutdown, a provider crash, a daemon
restart), `WriterFence.isolate` reaps every recorded process that is still alive, its descendants
included, and drops the records of the ones that are gone. A turn settles only once no recorded
writer survives, so the next turn can resume the session without a second writer.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

import psutil

from base.host.boundary.untyped import object_of, object_sequence
from base.host.proc import terminate_owned_tree
from base.log import logger
from base.native_process.ownership import OwnedProcess, capture_tree
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites

_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_provider_processes (
    pid INTEGER NOT NULL CHECK (pid > 0),
    birth REAL NOT NULL,
    starttime INTEGER CHECK (starttime IS NULL OR starttime > 0),
    PRIMARY KEY (pid, birth)
) STRICT
"""

type Reaper = Callable[[Sequence[OwnedProcess]], tuple[OwnedProcess, ...]]


def reap_processes(recorded: Sequence[OwnedProcess]) -> tuple[OwnedProcess, ...]:
    """Terminate each recorded process tree that is still alive; return the survivors."""
    members: set[OwnedProcess] = set()
    for identity in recorded:
        members |= capture_tree(identity)
    if members:
        terminate_owned_tree(tuple(members))
    return tuple(identity for identity in recorded if identity.live())


def _has_table(conn: Connection) -> bool:
    found = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_provider_processes'"
        ).fetchone
    )
    return found == (1,)


def _recorded(conn: Connection) -> tuple[OwnedProcess, ...]:
    if not _has_table(conn):
        return ()
    rows = object_sequence(
        conn.execute("SELECT pid, birth, starttime FROM host_provider_processes").fetchall()
    )
    recorded: list[OwnedProcess] = []
    for row in rows:
        match row:
            case (int() as pid, float() as birth, int() | None as starttime):
                recorded.append(OwnedProcess(pid, birth, starttime))
            case _:
                raise ValueError("Invalid provider process fence row")
    return tuple(recorded)


@dataclass(frozen=True, slots=True)
class WriterFence:
    writes: HostLocalWrites
    reap: Reaper = reap_processes

    def record(self, agent: UUID, pid: int | None) -> None:
        """Record a provider process before its turn input is submitted."""
        if pid is None:
            return
        try:
            identity = OwnedProcess.capture(psutil.Process(pid))
        except psutil.NoSuchProcess:
            return
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
            _ = conn.execute(_SCHEMA)
            _ = conn.execute(
                "INSERT OR IGNORE INTO host_provider_processes (pid, birth, starttime) "
                "VALUES (?, ?, ?)",
                (identity.pid, identity.birth, identity.starttime),
            )

    def forget(self, agent: UUID, pid: int) -> None:
        """Drop a provider process record after its process exited."""
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
            if _has_table(conn):
                _ = conn.execute("DELETE FROM host_provider_processes WHERE pid = ?", (pid,))

    def isolate(self, agent: UUID) -> bool:
        """Reap the Agent's recorded provider processes; True once none of them is alive."""
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            recorded = _recorded(conn)
        if not recorded:
            return True
        survivors = self.reap(recorded)
        gone = tuple(identity for identity in recorded if identity not in survivors)
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _):
            _ = conn.executemany(
                "DELETE FROM host_provider_processes WHERE pid = ? AND birth = ?",
                ((identity.pid, identity.birth) for identity in gone),
            )
        if survivors:
            logger.error(
                "Agent {} provider writer isolation failed: {} process(es) survived the reap",
                agent,
                len(survivors),
            )
        return not survivors
