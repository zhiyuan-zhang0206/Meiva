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
from langchain_core.messages import (
    BaseMessage,
    HumanMessage,
)
from langchain_core.runnables import RunnableConfig

from base.agents.messages.inbound import ClaimedInbound, InboundKind
from base.api_contracts.harness.arp.jsonl import (
    AncestorFrame,
    CompactFrame,
    HostedContextFrame,
    MeivaPrompt,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec
from base.api_contracts.harness.values import NoteTag, OpenQuestion
from base.api_contracts.host.host_capability_wire import BornAncestor
from base.api_contracts.machine_identity import MachineFacts
from base.clock import Clock
from base.clock.ids import new_uuid
from base.host.boundary.untyped import object_mapping
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.host.env.agent_slices import AgentSlices
from base.lm.provider_keys import ProviderKeys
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
from meiva import skills as meiva_skills
from meiva.support.context import HostedContext, MeivaContext, MeivaHarnessHostPrompt
from meiva.support.context.clients import ClientSet
from meiva.support.context.identity import AgentIdentity
from meiva.support.turn_resources import HostedServiceResources, HostedTurnResources
from meiva_harness.agent.checkpoint import AgentGraph
from meiva_harness.agent.execution.parent_facts import HostExecAttachment, ParentFacts
from meiva_harness.agent.graph import build_graph
from meiva_harness.agent.graph.node_log import flush_node_exit_aggregate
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
from meiva_harness.features.registry import builtin_registry
from meiva_harness.history.live_events import MessageEvents
from meiva_harness.input_composer.message import opening_note_message
from meiva_harness.lm.attach.context_budget import latest_input_tokens
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.messages.kwargs import read_meiva_kwargs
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


@dataclass(frozen=True, slots=True)
class HarnessOutcome:
    status: Literal["completed", "interrupted"]
    checkpoint_id: str
    turn: int
    input_keys: tuple[str, ...]
    detail: str | None = None
    used_tokens: int | None = None


class _GraphHooks:
    flush_node_logs = staticmethod(flush_node_exit_aggregate)

    def configure(self, agent_id: int, ctx: MeivaContext) -> RunnableConfig:
        return graph_config(
            agent_id,
            ["meiva", "meiva-harness"],
            {"agent_id": agent_id, "host_local": True},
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


def harness_environment(spec: HarnessLaunchSpec) -> dict[str, str]:
    """The closed launch environment plus the SDK socket derived from the spec field."""
    environment = dict(spec.environment)
    if spec.host_sdk_socket is not None:
        environment[HOST_SDK_SOCKET_ENV] = str(spec.host_sdk_socket)
    return environment


def _born_ancestor(item: AncestorFrame) -> BornAncestor:
    return BornAncestor(agent_id=item.agent_id, label=item.label, host=item.host, depth=item.depth)


def hosted_context(hosted: HostedContextFrame) -> HostedContext:
    ancestors = tuple((_born_ancestor(item), item.workspace) for item in hosted.ancestors)
    return HostedContext(
        hosted.workspace,
        hosted.local_host,
        hosted.shared_memory,
        lambda: ancestors,
        builtin_registry().hosted_prompt(),
    )


def _opening_notes(frame: MeivaPrompt) -> tuple[HumanMessage, ...]:
    return tuple(opening_note_message(note) for note in frame.opening_notes)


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
        provider_keys: ProviderKeys,
        rng: random.Random,
        first: MeivaPrompt | CompactFrame,
        claim_provider: Callable[[], list[DeliveredInput]],
        questions_provider: Callable[[], Sequence[OpenQuestion]],
        stop_authority: LocalStopAuthority,
        observer: MessageEvents | None,
    ) -> None:
        self._spec = spec
        self._executable = str(executable)
        self._clock = clock
        self._catalog = catalog
        self._slices = slices
        self._llm = llm
        self._provider_keys = provider_keys
        self._rng = rng
        self._features = builtin_registry()
        self._first = first
        self._compact_claimed = False
        self._claim_provider = claim_provider
        self._questions_provider = questions_provider
        self._stops = stop_authority
        self._observer = observer
        self._inputs: dict[int, DeliveredInput] = {}
        self._order: list[DeliveredInput] = []
        self._final: tuple[str, CheckpointSeal, tuple[str, ...]] | None = None
        self._incarnation = RuntimeIncarnation(
            spec.thread_id,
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

    async def _claim(self) -> list[ClaimedInbound]:
        first = self._first
        if isinstance(first, CompactFrame):
            if self._compact_claimed:
                return []
            self._compact_claimed = True
            return [
                ClaimedInbound(
                    _COMPACT_CLAIM_ID,
                    self._spec.thread_id,
                    "",
                    InboundKind.COMPACT_REQUEST.value,
                    "user",
                    claimed_at=first.claimed_at,
                )
            ]
        batch = self._claim_provider()
        for item in batch:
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

    def _context(self, resources: HostedTurnResources) -> MeivaContext:
        spec = self._spec
        hosted = (
            None
            if self._first.hosted_context is None
            else hosted_context(self._first.hosted_context)
        )
        environment = self._environment()
        observer = self._observer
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
                inbound_notes=(
                    _opening_notes(self._first) if isinstance(self._first, MeivaPrompt) else ()
                ),
                agent_uuid=spec.agent,
            ),
            agent=self._slices,
            extensions=self._features,
            hosted_context=hosted,
            commands=CommandCatalog.system(
                skills=skills,
                home=spec.meiva_home,
                read_field=self._slices.read,
            ),
            catalog=self._catalog,
            provider_keys=self._provider_keys,
            identity=AgentIdentity(spec.thread_id, owns_loop=True),
            machine=MachineFacts.of(name=spec.node),
            clients=ClientSet(),
            meiva_home=spec.meiva_home,
            host_home=spec.host_home,
            user_home=spec.user_home,
            environ=environment,
            rng=self._rng,
            llm=self._llm,
            observe_message=None if observer is None else observer.observe,
            observe_context=None if observer is None else observer.observe_context,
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
        prior_notes: set[str | None] = (
            self._compact_failure_notes() if isinstance(self._first, CompactFrame) else set()
        )
        resources = HostedServiceResources()
        scope = await resources.turn()
        saver = SQLiteMeivaHarnessSaver(
            SQLiteCheckpointAccess(
                str(spec.thread_id),
                self._read,
                self._write,
                self._require_write_transaction,
                self._settle,
                context_window=self._catalog.context_windows.get(spec.model),
            )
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
                "checkpoints", (str(spec.thread_id), "", ""), "no final settlement checkpoint"
            )
        checkpoint_id, seal, keys = self._final
        interrupted = stop_seal_interrupted(seal)
        messages = self._checkpoint_messages(checkpoint_id)
        detail = "The turn was interrupted" if interrupted else None
        if isinstance(self._first, CompactFrame) and detail is None:
            failed = _compact_failure_messages(messages)
            detail = next((str(msg.content) for msg in failed if msg.id not in prior_notes), None)
        return HarnessOutcome(
            "interrupted" if interrupted else "completed",
            checkpoint_id,
            seal.turn,
            keys,
            detail=detail,
            used_tokens=latest_input_tokens(messages),
        )

    def _checkpoint_messages(self, checkpoint_id: str | None = None) -> list[BaseMessage]:
        with self._read() as conn:
            checkpoint = read_meiva_harness_checkpoint(
                conn, thread_id=str(self._spec.thread_id), checkpoint_id=checkpoint_id
            )
        if checkpoint is None:
            return []
        values = object_mapping(checkpoint.checkpoint.get("channel_values"))
        return as_messages(values["messages"]) if "messages" in values else []

    def _compact_failure_notes(self) -> set[str | None]:
        return {message.id for message in _compact_failure_messages(self._checkpoint_messages())}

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


def _compact_failure_messages(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    return [
        msg
        for msg in messages
        if read_meiva_kwargs(msg).get("meiva_note_tag") == NoteTag.COMPACT_FAILED
    ]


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
