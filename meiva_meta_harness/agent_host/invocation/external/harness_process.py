"""Host-local ownership of the own-session Antigravity process."""

from __future__ import annotations

from uuid import UUID

from base.host.env.process_lifecycle import ProcessKind, stop_plan
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva_meta_harness.agent_host.invocation.harness_process_store import read_harness_process
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.host.env.harness.owned_session import (
    capture_owned_session,
    stop_owned_session,
)


class HarnessProcessRecord:
    def __init__(self, writes: HostLocalWrites) -> None:
        self._writes = writes

    def install(self, agent: UUID, pid: int) -> None:
        self.reap(agent)
        session = capture_owned_session(pid, process_control=SYSTEM_PROCESS_CONTROL)
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            _ = conn.execute(
                "INSERT INTO host_harness_process (singleton, pid, pgid, started_at) "
                "VALUES (1, ?, ?, ?)",
                (session.pid, session.pgid, session.started_at),
            )

    def reap(self, agent: UUID) -> None:
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            session = read_harness_process(conn)
        if session is None:
            return
        plan = stop_plan(ProcessKind.EXTERNAL_CLI, harness="antigravity")
        stop_owned_session(session, plan=plan, process_control=SYSTEM_PROCESS_CONTROL)
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            _ = conn.execute(
                "DELETE FROM host_harness_process WHERE singleton = 1 AND pid = ? AND started_at = ?",
                (session.pid, session.started_at),
            )
