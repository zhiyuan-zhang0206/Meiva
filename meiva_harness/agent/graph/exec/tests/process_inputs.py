import asyncio
import os
import sys
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from langgraph.runtime import Runtime

from base.api_contracts.operation_ids import ExecutionIdentity
from base.clock.tests.fakes import system_clock
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home, resolve_meiva_home
from base.paths.home import user_home
from base.paths.host_home import host_home
from base.toolchain import editable_install
from meiva.support.context import MeivaContext
from meiva.support.context.tests.agents import fixture_identity
from meiva.support.turn_resources import HostedTurnResources
from meiva_harness.agent.execution.protocol import ResultPayload
from meiva_harness.agent.graph.exec._child_boundary import ParentFacts
from meiva_harness.agent.graph.exec.node import ExecDone, ExecResult
from meiva_harness.lm.providers.registry import build_model_catalog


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
# This process as a spawning parent, using the same fields as HarnessRuntime: the live environment, the working
# directory, the interpreter, the checkout that interpreter belongs to and the extra checkout its
# editable install may name.
def live_parent_facts() -> ParentFacts:
    account_home = user_home()
    return ParentFacts(
        environ=dict(os.environ),
        cwd=Path.cwd().resolve(),
        executable=sys.executable,
        source_root=editable_install.current_interpreter_source_root(sys.executable),
        editable_roots=(Path.home() / "Meiva",),
        node="test-node",
        user_home=account_home,
        host_home=host_home(os.environ, user_home=account_home),
        meiva_home=resolve_meiva_home(),
    )


# meiva:note
# This process as a spawning parent, minus the editable-install guard: whether the machine's
# checkout records are healthy is the guard's own tests' subject, not a real child's.
def real_parent(
    *,
    environ: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    executable: str | None = None,
    source_root: Path | None = None,
    editable_roots: tuple[Path, ...] | None = None,
) -> ParentFacts:
    facts = live_parent_facts()
    return ParentFacts(
        environ=facts.environ if environ is None else environ,
        cwd=facts.cwd if cwd is None else cwd,
        executable=facts.executable if executable is None else executable,
        source_root=source_root,
        editable_roots=facts.editable_roots if editable_roots is None else editable_roots,
        node=facts.node,
        user_home=facts.user_home,
        host_home=facts.host_home,
        meiva_home=facts.meiva_home,
    )


# meiva:note
# A turn context for the exec node. Without an admitted Meiva Harness turn the exec runs
# uninterruptibly, like an eval or container turn; a test that must interrupt binds a scripted
# stop authority to `hosted_resources` and queues the stop.
def exec_runtime(
    *,
    hosted_resources: HostedTurnResources | None = None,
    agent: AgentSlices | None = None,
) -> Runtime[MeivaContext]:
    return Runtime(
        context=MeivaContext(
            identity=fixture_identity(1),
            meiva_home=resolve_meiva_home(),
            hosted_resources=hosted_resources,
            agent=agent or fixture_slices(default_reader=defaults()),
            catalog=build_model_catalog(home=meiva_home()),
            clock_factory=system_clock,
        )
    )
