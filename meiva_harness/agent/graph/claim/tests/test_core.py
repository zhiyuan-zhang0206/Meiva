"""Restart signals bypass broad exception handling."""

from __future__ import annotations

from langgraph.runtime import Runtime

from base.agents.messages.inbound import ClaimedInbound
from base.api_contracts.runtime.execution.lifecycle_signals import AgentRestart
from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.tests.agent_identity import fixture_identity
from base.tests.langgraph_views import command_update
from meiva_harness.agent.graph.claim.node import claim_node_impl
from meiva_harness.agent.graph.claim.tests.claim_support import thread_config
from meiva_harness.agent.runtime.meiva_harness_contract import RuntimeOwnershipLostError
from meiva_harness.agent.state import AgentState
from meiva_harness.context.turn.run import HarnessContext


class TestLifecycleExceptions:
    def test_agent_restart_not_caught_by_except_exception(self) -> None:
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


async def test_explicit_meiva_harness_claim_port_is_used_without_postgres() -> None:
    async def superseded(*, ending: bool) -> list[ClaimedInbound]:
        del ending
        raise RuntimeOwnershipLostError("signed owner changed before claim")

    runtime = Runtime(
        context=HarnessContext(identity=fixture_identity(1), claim_meiva_harness_inbox=superseded)
    )
    command = await claim_node_impl(AgentState(halted=True), runtime, thread_config(7))
    assert command_update(command)["exit_requested"] is True
