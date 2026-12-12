"""Restart signals bypass broad exception handling."""

from __future__ import annotations

import psycopg
from langgraph.runtime import Runtime

from agent.graph.claim.node import claim_node_impl
from agent.graph.claim.tests.claim_support import thread_config
from agent.ownership.inbound import RuntimeOwnershipLostError
from agent.state import AgentState
from base.agents.context import MeivaContext
from base.agents.incarnation.lifecycle_signals import AgentRestart
from base.agents.messages.inbound import ClaimedInbound
from base.agents.tests.langgraph_views import command_update
from base.cluster.machine.tests.identity import machine_identity as machine_identity


class TestLifecycleExceptions:
    def test_agent_restart_not_caught_by_except_exception(
        self,
        db_conn: psycopg.Connection,
    ) -> None:
        """AgentRestart inherits SystemExit so broad Exception handlers cannot swallow the signal."""

        def _raise() -> None:
            raise AgentRestart

        caught_by_exception = False
        try:
            try:
                _raise()
            except Exception:
                caught_by_exception = True
        except AgentRestart:
            pass
        assert not caught_by_exception


async def test_explicit_native_claim_port_is_used_without_postgres() -> None:
    async def superseded() -> list[ClaimedInbound]:
        raise RuntimeOwnershipLostError("signed owner changed before claim")

    runtime = Runtime(context=MeivaContext(claim_native_inbox=superseded))
    command = await claim_node_impl(AgentState(halted=True), runtime, thread_config(7))
    assert command_update(command)["exit_requested"] is True
