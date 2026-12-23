"""One record per Agent of the harness process that writes its session."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID

from base.host.env.harness.owned_tree import (
    OwnedStop,
    OwnedTree,
    OwnedTreeSurvivedError,
    capture_owned_tree,
    stop_owned_tree,
)
from base.host.env.process_lifecycle import ProcessKind, stop_plan
from base.lm.harness.session.failure import HarnessStillRunningError
from base.log import logger
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from meiva_meta_harness.agent_host.invocation.harness_process_store import read_harness_process
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites


# meiva:note
# A harness process can outlive a Host that was killed: `claude` finishes the turn it is in before it
# reads the end of its input. Two processes must never write one session, so the record is made
# before a session gets its first input, and the recorded process is gone before the next Host reads
# the session's record, tells the Agent about the stop, or opens the session again.
# meiva:link docs/decisions/runtime/processes/2026-12-23-the-old-harness-process-ends-before-the-session-resumes.md
class HarnessProcessRecord:
    def __init__(self, writes: HostLocalWrites) -> None:
        self._writes = writes
        # What this Host installed. A kill at the end of a stop uses it: the database, or the lock
        # around it, can be what the stop hangs on.
        self._installed: dict[UUID, OwnedTree] = {}

    def install(self, agent: UUID, pid: int) -> None:
        tree = capture_owned_tree(pid, process_control=SYSTEM_PROCESS_CONTROL)
        if tree is not None:
            # Before the first step that can wait for the database.
            self._installed[agent] = tree
        self.reap(agent)
        if tree is None:
            # It already ended; its session reports that.
            return
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            _ = conn.execute(
                "INSERT INTO host_harness_process (singleton, pid, pgid, started_at) "
                "VALUES (1, ?, ?, ?)",
                (tree.pid, tree.pgid, tree.started_at),
            )

    def kill(self, agent: UUID) -> None:
        """Kill the process that this Host installed, and its children, without asking first or
        waiting for the database. The record stays until `reap` finds them gone."""
        tree = self._installed.get(agent)
        if tree is not None:
            _stop(agent, tree, at_once=True)

    def reap(self, agent: UUID) -> None:
        """Stop the recorded process and its children, or raise `HarnessStillRunningError`."""
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            tree = read_harness_process(conn)
        if tree is None:
            return
        _stop(agent, tree, at_once=False)
        with self._writes.local_turn_transaction(agent, write=True) as (conn, _):
            _ = conn.execute(
                "DELETE FROM host_harness_process WHERE singleton = 1 AND pid = ? AND started_at = ?",
                (tree.pid, tree.started_at),
            )
        if self._installed.get(agent) == tree:
            del self._installed[agent]


def _stop(agent: UUID, tree: OwnedTree, *, at_once: bool) -> None:
    # The signals and their waits are the same for every harness.
    plan = stop_plan(ProcessKind.EXTERNAL_CLI, harness="antigravity")
    if at_once:
        plan = replace(plan, signal=plan.kill_signal)
    try:
        stopped = stop_owned_tree(tree, plan=plan, process_control=SYSTEM_PROCESS_CONTROL)
    except OwnedTreeSurvivedError as error:
        raise HarnessStillRunningError(error.survivors) from error
    if stopped is OwnedStop.FOREIGN:
        logger.warning(
            "PID {} is not the harness process recorded for agent {}; it was left alone",
            tree.pid,
            agent,
        )
    elif stopped is OwnedStop.STOPPED:
        logger.info("Stopped the old harness process {} of agent {}", tree.pid, agent)
