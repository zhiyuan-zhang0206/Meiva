import asyncio
import os
import sys
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from langgraph.runtime import Runtime
from psycopg_pool import AsyncConnectionPool

from agent.execution.protocol import ResultPayload
from agent.graph.exec._child_boundary import ParentFacts
from agent.graph.exec.node import ExecDone, ExecOutputChunkPublisher, ExecResult
from base.agents.context import MeivaContext
from base.agents.sdk.operation_ids import ExecutionIdentity
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.config.tests.configuration import defaults, fixture_slices
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.deploy.release import editable_install
from base.events.live.bus import EventBus
from base.events.live.publisher import AgentEventPublisher
from base.events.live.tests.live_capture import idle_publisher
from base.host.env.agent_slices import AgentSlices
from base.native_process.turn_identity import HostedTurnResources
from base.packages.plugin_providers import build_model_catalog
from base.paths import meiva_home, resolve_meiva_home


@dataclass(frozen=True)
class ProcessCall:
    code: str
    context: MeivaContext
    cancel_event: asyncio.Event
    chunks: ExecOutputChunkPublisher
    state: Mapping[str, object]
    config_overlay: dict[str, object]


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
        chunks: ExecOutputChunkPublisher,
        *,
        state: Mapping[str, object],
        config_overlay: dict[str, object],
        execution_identity: ExecutionIdentity | None = None,
    ) -> Awaitable[Outcome]:
        call = ProcessCall(code, context, cancel_event, chunks, state, config_overlay)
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
# This process as a spawning parent, read the way the agent host reads itself at boot
# (`services.agent_runner.agent_host.daemon.read_parent_facts`): the live environment, the working
# directory, the interpreter, the checkout that interpreter belongs to and the extra checkout its
# editable install may name.
def live_parent_facts() -> ParentFacts:
    return ParentFacts(
        environ=dict(os.environ),
        cwd=Path.cwd().resolve(),
        executable=sys.executable,
        source_root=editable_install.current_interpreter_source_root(sys.executable),
        editable_roots=(Path.home() / "Meiva",),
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
    )


# meiva:note
# A turn context for the exec node. With no pool the turn has no inbound queue and its exec
# runs uninterruptibly, like an eval or container turn; a test that must interrupt passes the
# test database's pool and inserts a real pending row.
def exec_runtime(
    *,
    database_gate: ProcessDbGate,
    ops_pool: AsyncConnectionPool | None = None,
    hosted_resources: HostedTurnResources | None = None,
    event_publisher: AgentEventPublisher | None = None,
    agent: AgentSlices | None = None,
) -> Runtime[MeivaContext]:
    return Runtime(
        context=MeivaContext(
            meiva_home=resolve_meiva_home(),
            hosted_resources=hosted_resources,
            ops_pool=ops_pool,
            event_publisher=event_publisher or idle_publisher(),
            agent=agent or fixture_slices(default_reader=defaults()),
            db=Database.from_settings(gate=database_gate),
            bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
            catalog=build_model_catalog(home=meiva_home()),
            clock_factory=Clock.from_settings,
        )
    )
