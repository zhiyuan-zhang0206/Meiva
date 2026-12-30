"""Run one Meiva Harness turn session against ``meiva_harness.db``."""

from __future__ import annotations

import asyncio
import math
import random
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, aclosing, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from typing import Literal, Protocol
from uuid import UUID

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from base.agents.messages.inbound import ClaimedInbound, InboundKind
from base.api_contracts.harness.arp.events import ArpEvent
from base.api_contracts.harness.arp.jsonl import (
    CompactFrame,
    MeivaPrompt,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.api_contracts.harness.values import NoteTag, OpenQuestion
from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.clock import Clock
from base.clock.ids import new_uuid
from base.host.boundary.untyped import object_mapping
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.host.env.agent_slices import AgentSlices
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    RowDisposition,
    RuntimeIncarnation,
)
from base.native_process.stop_timing import (
    CANCEL_UNWIND_TIMEOUT_S,
    INTERRUPT_POLL_S,
    TURN_NO_PROGRESS_TIMEOUT_S,
)
from base.packages.composer_commands import CommandCatalog
from base.packages.skills.tree import Skill
from base.toolchain.editable_install import current_interpreter_source_root
from meiva_harness.agent.checkpoint import AgentGraph
from meiva_harness.agent.execution.parent_facts import HostExecAttachment, ParentFacts
from meiva_harness.agent.graph.build import build_graph
from meiva_harness.agent.graph.node_log import flush_node_exit_aggregate
from meiva_harness.agent.messages import has_conversation
from meiva_harness.agent.runtime.meiva_harness.checkpoint_messages import as_messages
from meiva_harness.agent.runtime.meiva_harness.graph_hooks import CompleteAbort
from meiva_harness.agent.runtime.meiva_harness.session import TurnCheckpoints
from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    InvalidMeivaHarnessCheckpointError,
    read_meiva_harness_checkpoint,
)
from meiva_harness.agent.runtime.meiva_harness.sqlite_saver import (
    SQLiteCheckpointAccess,
    SQLiteMeivaHarnessSaver,
)
from meiva_harness.agent.runtime.meiva_harness.turn import meiva_harness_checkpoint_config
from meiva_harness.agent.runtime.meiva_harness_contract import StallTiming
from meiva_harness.agent.runtime.meiva_harness_faults import TurnStallTimeoutError
from meiva_harness.agent.runtime.stop import LocalStopAuthority
from meiva_harness.agent.turn.runloop import graph_config
from meiva_harness.context.turn.resources import HostedServiceResources, HostedTurnResources
from meiva_harness.context.turn.run import HarnessContext, MeivaHarnessHostPrompt
from meiva_harness.features.registry import builtin_registry
from meiva_harness.history.live_events import MessageEvents
from meiva_harness.input_composer.prompt.sdk_adapter import read_skills
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.messages.kwargs import read_meiva_kwargs
from meiva_harness.messages.occupancy import context_occupancy
from meiva_harness.record_wire import database_path
from meiva_harness.storage.record import (
    ConsumedInput,
    record_consumed_inputs,
    stop_seal_interrupted,
)
from meiva_harness.storage.schema import MEIVA_HARNESS_DB

_SQLITE_TIMEOUT_S = 5.0
_COMPACT_CLAIM_ID = -1


@dataclass(frozen=True, slots=True)
class DeliveredInput:
    key: str
    claimed: ClaimedInbound


class ClaimProvider(Protocol):
    def __call__(self, *, ending: bool) -> Awaitable[list[DeliveredInput]]: ...


@dataclass(frozen=True, slots=True)
class HarnessOutcome:
    status: Literal["completed", "interrupted"]
    checkpoint_id: str
    turn: int
    input_keys: tuple[str, ...]
    used_tokens: int
    detail: str | None = None


class _GraphHooks:
    flush_node_logs = staticmethod(flush_node_exit_aggregate)

    def configure(self, thread_id: str, ctx: HarnessContext) -> RunnableConfig:
        return graph_config(
            thread_id,
            ["meiva", "meiva-harness"],
            {"agent_id": str(ctx.require_agent_id()), "host_local": True},
            incarnation=ctx.original_incarnation,
        )

    def prepare_abort(
        self,
        _error: Exception,
        _graph: object,
        _saver: object,
        _agent_id: UUID,
        _ctx: HarnessContext,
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


def harness_environment(spec: HarnessLaunchSpec) -> dict[str, str]:
    """The closed launch environment plus the SDK socket derived from the spec field."""
    environment = dict(spec.environment)
    if spec.host_sdk_socket is not None:
        environment[HOST_SDK_SOCKET_ENV] = str(spec.host_sdk_socket)
    return environment


class HarnessRuntime:
    def __init__(
        self,
        spec: HarnessLaunchSpec,
        *,
        executable: Path,
        clock: Clock,
        catalog: ModelCatalog,
        slices: AgentSlices,
        llm: BaseChatModel,
        rng: random.Random,
        first: MeivaPrompt | CompactFrame,
        claim_provider: ClaimProvider,
        questions_provider: Callable[[], Sequence[OpenQuestion]],
        stop_authority: LocalStopAuthority,
        observer: MessageEvents | None,
        send_event: Callable[[ArpEvent], Awaitable[None]],
        on_compaction: Callable[[], None],
    ) -> None:
        self._spec = spec
        self._executable = str(executable)
        self._clock = clock
        self._catalog = catalog
        self._slices = slices
        self._llm = llm
        self._rng = rng
        self._features = builtin_registry()
        self._first = first
        self._compact_claimed = False
        self._claim_provider = claim_provider
        self._questions_provider = questions_provider
        self._stops = stop_authority
        self._observer = observer
        self._send_event = send_event
        self._on_compaction = on_compaction
        self._inputs: dict[int, DeliveredInput] = {}
        self._order: list[DeliveredInput] = []
        self._final: tuple[str, CheckpointSeal, tuple[str, ...]] | None = None
        self._incarnation = RuntimeIncarnation(
            new_uuid(rng),
            new_uuid(rng),
        )

    def _read(self) -> AbstractContextManager[Connection]:
        return MEIVA_HARNESS_DB.read(
            database_path(self._spec.meiva_home, self._spec.agent), timeout_s=_SQLITE_TIMEOUT_S
        )

    def _write(self) -> AbstractContextManager[Connection]:
        return MEIVA_HARNESS_DB.write(
            database_path(self._spec.meiva_home, self._spec.agent),
            darwin=self._spec.darwin,
            timeout_s=_SQLITE_TIMEOUT_S,
        )

    def _require_write_transaction(self, conn: Connection) -> None:
        if not conn.in_transaction:
            raise RuntimeError("Meiva harness checkpoint requires a write transaction")

    def _settle(self, conn: Connection, checkpoint_id: str, seal: CheckpointSeal) -> None:
        records: list[ConsumedInput] = []
        consumed_ids: set[int] = set()
        for verdict in seal.verdicts:
            if verdict.disposition is not RowDisposition.CONSUME:
                continue
            if (
                isinstance(self._first, CompactFrame)
                and verdict.attempt.row_id == _COMPACT_CLAIM_ID
            ):
                continue
            item = self._inputs.get(verdict.attempt.row_id)
            if item is None or item.claimed.claimed_at != verdict.attempt.claimed_at:
                raise ValueError("Meiva harness checkpoint seals an unknown input verdict")
            records.append(
                ConsumedInput(
                    item.claimed.id,
                    item.key,
                    verdict.attempt.claimed_at,
                    checkpoint_id,
                    self._clock.now(),
                )
            )
            consumed_ids.add(verdict.attempt.row_id)
        record_consumed_inputs(conn, records)
        if seal.final:
            keys = tuple(item.key for item in self._order if item.claimed.id in consumed_ids)
            self._final = (checkpoint_id, seal, keys)

    async def _claim(self, *, ending: bool) -> list[ClaimedInbound]:
        first = self._first
        if isinstance(first, CompactFrame):
            if self._compact_claimed:
                return []
            self._compact_claimed = True
            return [
                ClaimedInbound(
                    _COMPACT_CLAIM_ID,
                    self._spec.agent,
                    "",
                    InboundKind.COMPACT_REQUEST.value,
                    "user",
                    claimed_at=first.claimed_at,
                )
            ]
        batch = await self._claim_provider(ending=ending)
        for item in batch:
            if item.claimed.kind != InboundKind.CONTEXT:
                self._inputs[item.claimed.id] = item
                self._order.append(item)
        return [item.claimed for item in batch]

    async def _open_questions(self) -> Sequence[OpenQuestion]:
        return tuple(self._questions_provider())

    def _environment(self) -> dict[str, str]:
        return harness_environment(self._spec)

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

    def _context(self, resources: HostedTurnResources) -> HarnessContext:
        spec = self._spec
        observer = self._observer

        async def observe_message(message_id: str, message: AIMessage | ToolMessage) -> None:
            if observer is not None:
                for event in observer.observe(message_id, message):
                    await self._send_event(event)

        async def observe_context(messages: Sequence[BaseMessage]) -> None:
            if observer is not None:
                for event in observer.observe_context(messages):
                    await self._send_event(event)

        skills: Callable[[], Sequence[Skill]] = (
            _no_skills
            if "skills" in self._slices.prompt.sdk_disable
            else _skills_reader(spec.meiva_home, spec.user_home, spec.workspace)
        )
        return HarnessContext(
            clock_factory=lambda: self._clock,
            hosted_resources=resources,
            original_incarnation=self._incarnation,
            claim_meiva_harness_inbox=self._claim,
            meiva_harness_host_prompt=MeivaHarnessHostPrompt(self._open_questions),
            agent=self._slices,
            extensions=self._features,
            commands=CommandCatalog.system(
                skills=skills,
                home=spec.meiva_home,
                read_field=self._slices.read,
            ),
            catalog=self._catalog,
            identity=AgentIdentity(spec.agent, owns_loop=True),
            meiva_home=spec.meiva_home,
            user_home=spec.user_home,
            rng=self._rng,
            llm=self._llm,
            observe_preview=None if observer is None else observer.observe_chunk,
            observe_message=None if observer is None else observe_message,
            observe_context=None if observer is None else observe_context,
            observe_compaction=self._on_compaction,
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
            self._executable,
            current_interpreter_source_root(self._executable),
            (),
            spec.node,
            spec.user_home,
            spec.host_home,
            spec.meiva_home,
            host_sdk=attachment,
        )

    async def run(self) -> HarnessOutcome:
        spec = self._spec
        before = (
            await asyncio.to_thread(self._checkpoint_messages)
            if isinstance(self._first, CompactFrame)
            else []
        )
        resources = HostedServiceResources()
        scope = await resources.turn()
        saver = SQLiteMeivaHarnessSaver(
            SQLiteCheckpointAccess(
                spec.thread_id,
                self._read,
                self._write,
                self._require_write_transaction,
                self._settle,
                context_window=self._catalog.context_windows.get(spec.model),
            ),
            rng=self._rng,
        )
        ctx = self._context(scope)
        graph = build_graph(saver, self._features, parent=self._parent(), rng=self._rng)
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
                "checkpoints", (spec.thread_id, "", ""), "no final settlement checkpoint"
            )
        checkpoint_id, seal, keys = self._final
        interrupted = stop_seal_interrupted(seal)
        messages = await asyncio.to_thread(self._checkpoint_messages, checkpoint_id)
        detail = "The turn was interrupted" if interrupted else None
        if isinstance(self._first, CompactFrame) and detail is None:
            detail = _compact_failure(before, messages)
        return HarnessOutcome(
            "interrupted" if interrupted else "completed",
            checkpoint_id,
            seal.turn,
            keys,
            detail=detail,
            used_tokens=context_occupancy(messages),
        )

    def _checkpoint_messages(self, checkpoint_id: str | None = None) -> list[BaseMessage]:
        return checkpoint_messages(
            database_path(self._spec.meiva_home, self._spec.agent),
            self._spec.thread_id,
            checkpoint_id,
        )

    async def _seal_stall_checkpoint(
        self,
        graph: AgentGraph,
        ctx: HarnessContext,
        hooks: _GraphHooks,
    ) -> None:
        turn = ctx.meiva_harness_turn
        if turn is None:
            raise InvalidMeivaHarnessCheckpointError(
                "checkpoints",
                (self._spec.thread_id, "", ""),
                "stall had no Meiva Harness turn",
            )
        config = meiva_harness_checkpoint_config(
            hooks.configure(self._spec.thread_id, ctx), stall_settlement=True
        )
        _ = await graph.aupdate_state(
            config,
            {
                MEIVA_HARNESS_CHECKPOINT_CHANNEL: turn.checkpoint(
                    final=True, publish_deferrals=True
                ),
                "messages": [],
            },
        )


def checkpoint_messages(
    database: Path, thread_id: str, checkpoint_id: str | None = None
) -> list[BaseMessage]:
    """The conversation a checkpoint holds, the last one when none is named."""
    with MEIVA_HARNESS_DB.read_if_installed(database, timeout_s=_SQLITE_TIMEOUT_S) as conn:
        if conn is None:
            return []
        checkpoint = read_meiva_harness_checkpoint(
            conn, thread_id=thread_id, checkpoint_id=checkpoint_id
        )
    if checkpoint is None:
        return []
    values = object_mapping(checkpoint.checkpoint.get("channel_values"))
    return as_messages(values["messages"]) if "messages" in values else []


def _compact_failure(before: Sequence[BaseMessage], after: Sequence[BaseMessage]) -> str | None:
    """Why a compact command left the window as it was, or None when it was compacted."""
    if not has_conversation(before):
        return "There is no conversation to compact yet."
    known = {message.id for message in before}
    failures = (
        str(message.content)
        for message in after
        if read_meiva_kwargs(message).get("meiva_note_tag") == NoteTag.COMPACT_FAILED
        and message.id not in known
    )
    return next(failures, None)


def _no_skills() -> Sequence[Skill]:
    return ()


def _skills_reader(home: Path, user_home: Path, workspace: Path) -> Callable[[], Sequence[Skill]]:
    return partial(
        read_skills,
        (),
        home=home,
        user_home=user_home,
        workspace=workspace,
    )


__all__ = [
    "DeliveredInput",
    "HarnessOutcome",
    "HarnessRuntime",
    "build_slices",
    "checkpoint_messages",
    "harness_environment",
]
