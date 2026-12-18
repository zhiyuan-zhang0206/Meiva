import asyncio
import os
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from langgraph.runtime import Runtime

from agent.execution.protocol import ResultPayload
from agent.graph.exec._child_boundary import ParentFacts
from agent.graph.exec.node import ExecDone, ExecResult
from base.agents.context import MeivaContext
from base.agents.sdk.operation_ids import ExecutionIdentity
from base.clock.tests.fakes import system_clock
from base.config.tests.configuration import defaults, fixture_slices
from base.host.env.agent_slices import AgentSlices
from base.lm.providers.registry import build_model_catalog
from base.native_process.turn_identity import HostedTurnResources
from base.paths import meiva_home, resolve_meiva_home


@dataclass(frozen=True)
class ProcessCall:
    code: str
    context: MeivaContext
    cancel_event: asyncio.Event
    state: Mapping[str, object]
    settings: Mapping[str, object]


type Outcome = tuple[ExecResult, ResultPayload | None]


# meiva:note
# The exec node's process answering from a script, in call order. It keeps no record of the
# calls: a test that needs to know what reached the process subclasses `answer` and lets the
# outcome carry it, so the assertion reads the node's own result.
class ScriptedExecProcess:
    def __init__(self, outcomes: Sequence[Outcome]) -> None:
        self.outcomes = iter(outcomes)

    def run(
        self,
        code: str,
        context: MeivaContext,
        cancel_event: asyncio.Event,
        *,
        state: Mapping[str, object],
        settings: Mapping[str, object],
        execution_identity: ExecutionIdentity | None = None,
    ) -> Awaitable[Outcome]:
        call = ProcessCall(code, context, cancel_event, state, settings)
        return self.answer(call, next(self.outcomes))

    async def answer(self, call: ProcessCall, outcome: Outcome) -> Outcome:
        return outcome


# meiva:note
# Runs no code: each output names the code and the listed state fields the node handed to the
# process, so the tool result the node commits shows what reached it.
class ReportingExecProcess(ScriptedExecProcess):
    def __init__(self, outcomes: Sequence[Outcome], *, report: Sequence[str] = ()) -> None:
        super().__init__(outcomes)
        self.report = tuple(report)

    async def answer(self, call: ProcessCall, outcome: Outcome) -> Outcome:
        result, payload = outcome
        assert isinstance(result, ExecDone)
        seen = " ".join(f"{field}={call.state[field]!r}" for field in self.report)
        return replace(result, output=f"{call.code} | {seen}"), payload


# meiva:note
# This process as a submitting parent, read the way the agent host reads itself at boot: the live
# environment, the working directory and a node name. The interpreter and its checkout are the
# Execution Host's own.
def live_parent_facts() -> ParentFacts:
    return ParentFacts(environ=dict(os.environ), cwd=Path.cwd().resolve(), node="test-node")


def real_parent(
    *, environ: Mapping[str, str] | None = None, cwd: Path | None = None
) -> ParentFacts:
    facts = live_parent_facts()
    return ParentFacts(
        environ=facts.environ if environ is None else environ,
        cwd=facts.cwd if cwd is None else cwd,
        node=facts.node,
    )


# meiva:note
# A turn context for the exec node. Without an admitted Native turn the exec runs
# uninterruptibly, like an eval or container turn; a test that must interrupt binds a scripted
# stop authority to `hosted_resources` and queues the stop.
def exec_runtime(
    *,
    hosted_resources: HostedTurnResources | None = None,
    agent: AgentSlices | None = None,
) -> Runtime[MeivaContext]:
    return Runtime(
        context=MeivaContext(
            meiva_home=resolve_meiva_home(),
            hosted_resources=hosted_resources,
            agent=agent or fixture_slices(default_reader=defaults()),
            catalog=build_model_catalog(home=meiva_home()),
            clock_factory=system_clock,
        )
    )
