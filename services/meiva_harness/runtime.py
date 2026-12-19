"""Run one Meiva Harness turn session against ``meiva_harness.db``."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, aclosing, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from typing import Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, messages_from_dict
from langchain_core.runnables import RunnableConfig

from agent.checkpoint import AgentGraph
from agent.execution.parent_facts import HostExecAttachment, ParentFacts
from agent.graph import build_graph
from agent.graph.node_log import flush_node_exit_aggregate
from agent.runtime.meiva_harness.graph_hooks import CompleteAbort
from agent.runtime.meiva_harness.session import TurnCheckpoints
from agent.runtime.meiva_harness.sqlite_checkpoint import InvalidMeivaHarnessCheckpointError
from agent.runtime.meiva_harness.sqlite_saver import SQLiteCheckpointAccess, SQLiteMeivaHarnessSaver
from agent.runtime.meiva_harness.turn import meiva_harness_checkpoint_config
from agent.runtime.meiva_harness_contract import StallTiming
from agent.runtime.meiva_harness_faults import TurnStallTimeoutError
from agent.turn.runloop import graph_config
from base.agents.context import HostedContext, MeivaContext, MeivaHarnessHostPrompt
from base.agents.context.clients import ClientSet
from base.agents.context.extensions import EMPTY
from base.agents.context.identity import AgentIdentity
from base.agents.incarnation.host_capability_wire import BornAncestor
from base.agents.messages.inbound import ClaimedInbound
from base.agents.questions.model import OpenQuestion
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.clock.ids import new_uuid
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.credentials import HostCredentials
from base.host.env.agent_env import (
    HOST_SDK_SOCKET_ENV,
    WEB_CREDENTIAL_NAMES,
)
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.native_process.runtime_incarnation import (
    HOSTED_WRITE_ACTIVATION_VERSION,
    MEIVA_HARNESS_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    RowDisposition,
    RuntimeIncarnation,
    RuntimeWriteLease,
)
from base.native_process.stop_timing import (
    CANCEL_UNWIND_TIMEOUT_S,
    INTERRUPT_POLL_S,
    TURN_NO_PROGRESS_TIMEOUT_S,
)
from base.native_process.turn_identity import HostedServiceResources, HostedTurnResources
from base.packages.composer_commands import CommandCatalog
from base.packages.skills.tree import Skill
from base.toolchain.editable_install import current_interpreter_source_root
from meiva import skills as meiva_skills
from meiva_builtins.features.registry import builtin_registry, meiva_harness_memory_context
from services.meiva_harness.launch_spec import HarnessLaunchSpec
from services.meiva_harness.protocol import AncestorFrame, InputFrame
from services.meiva_harness.record import (
    ConsumedInput,
    record_consumed_inputs,
    stop_seal_interrupted,
)
from services.meiva_harness.stop import LocalStopAuthority

_SQLITE_TIMEOUT_S = 5.0


@dataclass(frozen=True, slots=True)
class DeliveredInput:
    frame: InputFrame
    claimed: ClaimedInbound


@dataclass(frozen=True, slots=True)
class HarnessOutcome:
    status: Literal["completed", "interrupted"]
    checkpoint_id: str
    inbox_id: int
    turn: int
    input_keys: tuple[str, ...]
    detail: str | None = None


class _GraphHooks:
    flush_node_logs = staticmethod(flush_node_exit_aggregate)

    def configure(self, agent_id: int, ctx: MeivaContext) -> RunnableConfig:
        return graph_config(
            agent_id,
            ["meiva", "meiva-harness"],
            {"agent_id": agent_id, "host_local": True},
            ctx.require_agent().kernel.checkpoint_interval,
            incarnation=ctx.original_incarnation,
        )

    def prepare_abort(
        self,
        _error: Exception,
        _graph: object,
        _saver: object,
        _agent_id: int,
        _ctx: MeivaContext,
        _config: object,
    ) -> CompleteAbort | None:
        return None

    def is_settled_abort(self, _error: BaseException, /) -> bool:
        return False


@contextmanager
def _no_process_registration(_pid: int) -> Generator[None]:
    yield


def build_slices(settings: Mapping[str, object]) -> AgentSlices:
    def missing(domain: str, field: str) -> object:
        raise KeyError(f"launch spec delivered no setting {field!r} (domain {domain!r})")

    return AgentSlices.resolve(dict(settings), default_reader=missing)


def harness_environment(spec: HarnessLaunchSpec, credentials: HostCredentials) -> dict[str, str]:
    """The non-secret launch environment plus the allowlisted credentials read from the file."""
    environment = dict(spec.environment)
    delivered = credentials.delivered()
    for name in sorted(WEB_CREDENTIAL_NAMES):
        value = delivered.get(name)
        if value is not None:
            environment[name] = value
    if spec.host_sdk_socket is not None:
        environment[HOST_SDK_SOCKET_ENV] = str(spec.host_sdk_socket)
    return environment


_BORN_FIELD_NAMES = tuple(BornAncestor.model_fields)


def _born_ancestor(item: AncestorFrame) -> BornAncestor:
    values = (item.agent_id, item.label, item.host, item.depth)
    return BornAncestor.model_validate(dict(zip(_BORN_FIELD_NAMES, values, strict=True)))


def _hosted_context(frame: InputFrame) -> HostedContext | None:
    hosted = frame.hosted_context
    if hosted is None:
        return None
    ancestors = tuple((_born_ancestor(item), item.workspace) for item in hosted.ancestors)
    return HostedContext(
        hosted.workspace,
        hosted.local_host,
        hosted.shared_memory,
        lambda: ancestors,
        builtin_registry().hosted_prompt(),
    )


def _opening_notes(frame: InputFrame) -> tuple[HumanMessage, ...]:
    if not frame.opening_notes:
        return ()
    parsed = messages_from_dict([dict(item) for item in frame.opening_notes])
    notes: list[HumanMessage] = []
    for message in parsed:
        if not isinstance(message, HumanMessage):
            raise TypeError("input opening notes must be human messages")
        notes.append(message)
    return tuple(notes)


class HarnessRuntime:
    def __init__(
        self,
        spec: HarnessLaunchSpec,
        *,
        clock: Clock,
        catalog: ModelCatalog,
        slices: AgentSlices,
        llm: BaseChatModel,
        provider_keys: ProviderKeys,
        credentials: HostCredentials,
        rng: random.Random,
        first: InputFrame,
        claim_provider: Callable[[], list[DeliveredInput]],
        questions_provider: Callable[[], Sequence[OpenQuestion]],
        stop_authority: LocalStopAuthority,
    ) -> None:
        self._spec = spec
        self._clock = clock
        self._catalog = catalog
        self._slices = slices
        self._llm = llm
        self._provider_keys = provider_keys
        self._credentials = credentials
        self._rng = rng
        self._first = first
        self._claim_provider = claim_provider
        self._questions_provider = questions_provider
        self._stops = stop_authority
        self._inputs: dict[int, DeliveredInput] = {}
        self._order: list[DeliveredInput] = []
        self._final: tuple[str, CheckpointSeal, tuple[str, ...]] | None = None
        self._incarnation = RuntimeIncarnation(
            spec.thread_id,
            stop_authority.generation,
            new_uuid(rng),
            RuntimeWriteLease(
                stop_authority.lease_id,
                spec.node,
                Harness.MEIVA.value,
                None,
                None,
                HOSTED_WRITE_ACTIVATION_VERSION,
            ),
        )

    def _read(self) -> AbstractContextManager[Connection]:
        return read_transaction(self._spec.database, timeout_s=_SQLITE_TIMEOUT_S)

    def _write(self) -> AbstractContextManager[Connection]:
        return write_transaction(
            self._spec.database, darwin=self._spec.darwin, timeout_s=_SQLITE_TIMEOUT_S
        )

    def _require_writer(self, conn: Connection) -> None:
        if not conn.in_transaction:
            raise RuntimeError("Meiva harness checkpoint requires a write transaction")

    def _settle(self, conn: Connection, checkpoint_id: str, seal: CheckpointSeal) -> None:
        records: list[ConsumedInput] = []
        consumed_ids: set[int] = set()
        for verdict in seal.verdicts:
            if verdict.disposition is not RowDisposition.CONSUME:
                continue
            item = self._inputs.get(verdict.attempt.row_id)
            if item is None or item.claimed.claimed_at != verdict.attempt.claimed_at:
                raise ValueError("Meiva harness checkpoint seals an unknown input verdict")
            records.append(
                ConsumedInput(
                    item.frame.inbox_id,
                    item.frame.input_key,
                    verdict.attempt.claimed_at,
                    checkpoint_id,
                    self._clock.now(),
                )
            )
            consumed_ids.add(verdict.attempt.row_id)
        record_consumed_inputs(conn, records)
        if seal.final:
            keys = tuple(
                item.frame.input_key for item in self._order if item.claimed.id in consumed_ids
            )
            self._final = (checkpoint_id, seal, keys)

    async def _claim(self) -> list[ClaimedInbound]:
        batch = self._claim_provider()
        for item in batch:
            self._inputs[item.claimed.id] = item
            self._order.append(item)
        return [item.claimed for item in batch]

    async def _open_questions(self) -> Sequence[OpenQuestion]:
        return tuple(self._questions_provider())

    def _environment(self) -> dict[str, str]:
        return harness_environment(self._spec, self._credentials)

    def _no_progress_timeout(self) -> float:
        value: object = self._spec.settings.get(
            "host_turn_no_progress_timeout_seconds", TURN_NO_PROGRESS_TIMEOUT_S
        )
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(
                "launch spec host_turn_no_progress_timeout_seconds must be a positive number"
            )
        return float(value)

    def _context(self, resources: HostedTurnResources) -> MeivaContext:
        spec = self._spec
        hosted = _hosted_context(self._first)
        environment = self._environment()
        skills: Callable[[], Sequence[Skill]] = (
            _no_skills
            if "skills" in self._slices.prompt.sdk_disable
            else _skills_reader(spec.meiva_home, environment)
        )
        return MeivaContext(
            clock_factory=lambda: self._clock,
            hosted_resources=resources,
            original_incarnation=self._incarnation,
            claim_meiva_harness_inbox=self._claim,
            meiva_harness_host_prompt=MeivaHarnessHostPrompt(
                spec.workspace,
                self._first.label,
                self._open_questions,
                inbound_notes=_opening_notes(self._first),
                agent_uuid=spec.agent,
            ),
            agent=self._slices,
            extensions=(EMPTY if hosted is None else meiva_harness_memory_context()),
            hosted_context=hosted,
            commands=CommandCatalog.system(
                skills=skills,
                home=spec.meiva_home,
                read_field=self._slices.read,
            ),
            catalog=self._catalog,
            provider_keys=self._provider_keys,
            identity=AgentIdentity(spec.thread_id, owns_loop=True),
            clients=ClientSet(),
            meiva_home=spec.meiva_home,
            user_home=spec.meiva_home,
            environ=environment,
            rng=self._rng,
            llm=self._llm,
        )

    def _parent(self) -> ParentFacts:
        spec = self._spec
        environment = self._environment()
        attachment = (
            None
            if spec.host_sdk_socket is None
            else HostExecAttachment(spec.host_sdk_socket, _no_process_registration)
        )
        return ParentFacts(
            environment,
            spec.workspace,
            str(spec.executable),
            current_interpreter_source_root(str(spec.executable)),
            (),
            spec.node,
            host_sdk=attachment,
        )

    async def run(self) -> HarnessOutcome:
        spec = self._spec
        resources = HostedServiceResources()
        scope = await resources.turn()
        saver = SQLiteMeivaHarnessSaver(
            SQLiteCheckpointAccess(
                str(spec.thread_id),
                self._read,
                self._write,
                self._require_writer,
                self._settle,
                self._incarnation,
            )
        )
        ctx = self._context(scope)
        graph = build_graph(saver, EMPTY, parent=self._parent(), rng=self._rng)
        hooks = _GraphHooks()
        session = TurnCheckpoints(saver, graph, hooks).session(
            spec.thread_id,
            ctx,
            StallTiming(
                scan_interval_s=INTERRUPT_POLL_S,
                no_progress_timeout_s=self._no_progress_timeout(),
                unwind_timeout_s=CANCEL_UNWIND_TIMEOUT_S,
            ),
            stops=self._stops.authority,
        )
        try:
            await session.start()
            async with aclosing(session.updates()) as updates:
                _ = await session.submit(1)
                try:
                    observation = await anext(updates)
                    _ = await session.reconcile(observation, planned_stop=False)
                except TurnStallTimeoutError:
                    await self._seal_stall_checkpoint(graph, ctx, hooks)
        finally:
            try:
                _ = await session.close()
            finally:
                await resources.aclose()
        if self._final is None:
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoints", (str(spec.thread_id), "", ""), "no final settlement checkpoint"
            )
        checkpoint_id, seal, keys = self._final
        interrupted = stop_seal_interrupted(seal)
        return HarnessOutcome(
            "interrupted" if interrupted else "completed",
            checkpoint_id,
            self._first.inbox_id,
            seal.turn,
            keys,
            detail="The turn was interrupted" if interrupted else None,
        )

    async def _seal_stall_checkpoint(
        self,
        graph: AgentGraph,
        ctx: MeivaContext,
        hooks: _GraphHooks,
    ) -> None:
        turn = ctx.meiva_harness_turn
        if turn is None:
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoints",
                (str(self._spec.thread_id), "", ""),
                "stall had no Meiva Harness turn",
            )
        config = meiva_harness_checkpoint_config(hooks.configure(self._spec.thread_id, ctx))
        _ = await graph.aupdate_state(
            config,
            {
                MEIVA_HARNESS_CHECKPOINT_CHANNEL: turn.checkpoint(
                    final=True, publish_deferrals=True
                ),
                "messages": [],
            },
        )


def _no_skills() -> Sequence[Skill]:
    return ()


def _skills_reader(home: Path, environ: Mapping[str, str]) -> Callable[[], Sequence[Skill]]:
    return partial(meiva_skills.names_under, home=home, environ=environ)


__all__ = [
    "DeliveredInput",
    "HarnessOutcome",
    "HarnessRuntime",
    "build_slices",
    "harness_environment",
]
