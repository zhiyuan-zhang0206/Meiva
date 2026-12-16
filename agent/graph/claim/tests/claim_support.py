"""The claim-node test harness: a runtime around a fake LLM, a direct inbound INSERT of any kind, the thread config and the pool-visibility barrier."""

import os
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime

import meiva
from agent.graph.hooks.tests.scripted_model import asks_for_summary, closing_chunk
from agent.graph.interrupt.tests.native_owner import as_native_owner
from base.agents.context import MeivaContext
from base.agents.context.identity import AgentIdentity
from base.agents.messages.inbound import ClaimedInbound
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.config.tests.configuration import defaults, fixture_slices
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.publisher import AgentEventPublisher
from base.host.boundary.fields import str_field
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.packages.composer_commands import CommandCatalog
from base.packages.plugin_providers import build_model_catalog
from base.packages.plugins.extensions import EMPTY, ExtensionRegistry
from base.paths import meiva_home, resolve_meiva_home

__all__ = [
    "make_runtime",
    "queue_inbound",
    "scalar",
    "scalar_int",
    "scripted_inbox",
    "thread_config",
    "timeline_items",
]


# meiva:note
# A model that answers one compaction summary, as a streamed call (the call shape of generate_summary, which binds the same tool as the main llm node). Any other generation is an assertion failure.
class SummaryModel(BaseChatModel):
    summary: str
    summary_requests: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-summary"

    def bind_tools(
        self,
        tools: Sequence[dict[str, object] | type | Callable[..., object] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: object,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        raise AssertionError("the claim node never makes a non-streaming request")

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        if not asks_for_summary(messages):
            raise AssertionError("an ordinary generation nobody scripted")
        self.summary_requests += 1
        yield ChatGenerationChunk(message=closing_chunk(AIMessage(content=self.summary)))


def make_fake_llm(summary: str = "synthetic compaction summary") -> SummaryModel:
    return SummaryModel(summary=summary)


def snapshot_items(events: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    found: list[Mapping[str, object]] = []
    for event in events:
        items = event.get("items", [])
        assert is_object_list(items)
        for item in items:
            assert is_object_dict(item)
            found.append(item)
    return found


def timeline_items(events: Sequence[Mapping[str, object]]) -> dict[str, Mapping[str, object]]:
    return {str_field(item, "item_id"): item for item in snapshot_items(events)}


def scalar(row: tuple[object, ...] | None) -> object:
    assert row is not None
    return row[0]


def scalar_int(row: tuple[object, ...] | None) -> int:
    value = scalar(row)
    assert isinstance(value, int)
    return value


# meiva:note
# Assembles a claim Runtime borrowing the test SDK root's clients and machine. It carries no Native
# inbox, so the claim node takes the container early-return path. SSE fan-out goes through `ctx.event_publisher.emit`; the
# default is a sink so the node's `assert ctx.event_publisher` passes, and a test that reads the
# published events passes `live_events.publisher`.
def make_runtime(
    *,
    llm: BaseChatModel | None = None,
    event_publisher: AgentEventPublisher | None = None,
    extensions: ExtensionRegistry = EMPTY,
    agent_id: int | None = None,
    timestamps_enabled: bool | None = None,
    inbox: list[ClaimedInbound] | None = None,
    database_gate: ProcessDbGate,
) -> Runtime[MeivaContext]:
    retained = meiva.context
    if agent_id is None and inbox:
        agent_id = inbox[0].agent_id
    ctx = MeivaContext(
        meiva_home=resolve_meiva_home(),
        environ=os.environ,
        user_home=Path.home(),
        clients=retained.clients,
        machine=retained.machine,
        original_incarnation=retained.original_incarnation,
        identity=AgentIdentity(agent_id=agent_id, owns_loop=True) if agent_id is not None else None,
        llm=llm if llm is not None else make_fake_llm(),
        event_publisher=event_publisher if event_publisher is not None else MagicMock(),
        agent=fixture_slices(
            default_reader=(
                defaults()
                if timestamps_enabled is None
                else defaults(general__message_timestamps=timestamps_enabled)
            )
        ),
        clock_factory=Clock.from_settings,
        extensions=extensions,
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
        catalog=build_model_catalog(home=meiva_home()),
        commands=CommandCatalog.system(skills=list, home=meiva_home()),
    )
    if inbox is not None:
        return _owning(ctx, [inbox])
    return Runtime(context=ctx)


# meiva:note
# The Native inbox as a script: each claim takes the next batch, and an exhausted script is an empty
# inbox, which is what a consumed row looks like to the next claim.
def scripted_inbox(
    *batches: list[ClaimedInbound], agent_id: int, database_gate: ProcessDbGate
) -> Runtime[MeivaContext]:
    return _owning(make_runtime(agent_id=agent_id, database_gate=database_gate).context, batches)


# meiva:note
# A hosted owner's context over `batches`: the owner prompt the host's turn carries, and an inbox
# where each claim takes the next batch.
def _owning(ctx: MeivaContext, batches: Sequence[list[ClaimedInbound]]) -> Runtime[MeivaContext]:
    pending = deque(batches)

    async def claim() -> list[ClaimedInbound]:
        return pending.popleft() if pending else []

    owner = as_native_owner(ctx, resolve_meiva_home())
    return Runtime(context=replace(owner, claim_native_inbox=claim))


# meiva:note
# Queues one inbound row for a test's scripted inbox, the way the host's inbox would hand it over,
# and returns its id.
def queue_inbound(
    rows: list[ClaimedInbound], tid: int, content: str, kind: str, source: str = "system"
) -> int:
    row_id = len(rows) + 1
    rows.append(ClaimedInbound(id=row_id, agent_id=tid, content=content, kind=kind, source=source))
    return row_id


def thread_config(tid: int) -> RunnableConfig:
    return {
        "configurable": {
            "thread_id": str(
                tid,
            )
        }
    }
