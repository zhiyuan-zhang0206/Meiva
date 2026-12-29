"""The claim-node test harness: a runtime around a fake LLM, a direct inbound INSERT of any kind, the thread config and the pool-visibility barrier."""

import os
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from pathlib import Path

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.base import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime

import meiva
from base.agents.messages.inbound import ClaimedInbound
from base.clock.tests.fakes import system_clock
from base.host.env.tests.configuration import defaults, fixture_slices
from base.packages.composer_commands import CommandCatalog
from base.paths import meiva_home, resolve_meiva_home
from base.tests.agent_ids import agent_uuid
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import EMPTY, ExtensionRegistry
from meiva.support.context.tests.agents import fixture_identity
from meiva_harness.agent.graph.hooks.tests.scripted_model import asks_for_summary, closing_chunk
from meiva_harness.agent.graph.interrupt.tests.meiva_harness_host import as_meiva_harness_host
from meiva_harness.lm.providers.registry import build_model_catalog

__all__ = [
    "make_runtime",
    "queue_inbound",
    "scalar",
    "scalar_int",
    "scripted_inbox",
    "thread_config",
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


def scalar(row: tuple[object, ...] | None) -> object:
    assert row is not None
    return row[0]


def scalar_int(row: tuple[object, ...] | None) -> int:
    value = scalar(row)
    assert isinstance(value, int)
    return value


# meiva:note
# Assembles a claim Runtime borrowing the test SDK root's clients and machine. It carries no Meiva Harness
# inbox, so the claim node takes the container early-return path.
def make_runtime(
    *,
    llm: BaseChatModel | None = None,
    extensions: ExtensionRegistry = EMPTY,
    agent_id: int | None = None,
    timestamps_enabled: bool | None = None,
    inbox: list[ClaimedInbound] | None = None,
) -> Runtime[MeivaContext]:
    retained = meiva.context
    ctx = MeivaContext(
        meiva_home=resolve_meiva_home(),
        environ=os.environ,
        user_home=Path.home(),
        clients=retained.clients,
        host_identity=retained.host_identity,
        original_incarnation=retained.original_incarnation,
        identity=fixture_identity(1 if agent_id is None else agent_id),
        llm=llm if llm is not None else make_fake_llm(),
        agent=fixture_slices(
            default_reader=defaults(
                agent__history_dump_enabled=False,
                **(
                    {}
                    if timestamps_enabled is None
                    else {"general__message_timestamps": timestamps_enabled}
                ),
            )
        ),
        clock_factory=system_clock,
        extensions=extensions,
        catalog=build_model_catalog(home=meiva_home()),
        commands=CommandCatalog.system(
            skills=list, home=meiva_home(), read_field=lambda _domain, _field: True
        ),
    )
    if inbox is not None:
        return _owning(ctx, [inbox])
    return Runtime(context=ctx)


# meiva:note
# The Meiva Harness inbox as a script: each claim takes the next batch, and an exhausted script is an empty
# inbox, which is what a consumed row looks like to the next claim.
def scripted_inbox(*batches: list[ClaimedInbound], agent_id: int) -> Runtime[MeivaContext]:
    return _owning(make_runtime(agent_id=agent_id).context, batches)


# meiva:note
# A Meiva Harness host's context over `batches`: the host prompt its turn carries, and an inbox
# where each claim takes the next batch.
def _owning(ctx: MeivaContext, batches: Sequence[list[ClaimedInbound]]) -> Runtime[MeivaContext]:
    pending = deque(batches)

    async def claim(*, ending: bool) -> list[ClaimedInbound]:
        del ending
        return pending.popleft() if pending else []

    host_ctx = as_meiva_harness_host(ctx, resolve_meiva_home())
    return Runtime(context=replace(host_ctx, claim_meiva_harness_inbox=claim))


# meiva:note
# Queues one inbound row for a test's scripted inbox, the way the host's inbox would hand it over,
# and returns its id.
def queue_inbound(
    rows: list[ClaimedInbound], tid: int, content: str, kind: str, source: str = "system"
) -> int:
    row_id = len(rows) + 1
    rows.append(
        ClaimedInbound(
            id=row_id, agent_id=agent_uuid(tid), content=content, kind=kind, source=source
        )
    )
    return row_id


def thread_config(tid: int) -> RunnableConfig:
    return {
        "configurable": {
            "thread_id": str(
                tid,
            )
        }
    }
