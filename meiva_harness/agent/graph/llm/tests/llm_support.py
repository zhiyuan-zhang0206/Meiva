# meiva:note
# The pieces the llm node tests share: a chat model that plays scripted tries, a stream handler that can fail, and the runtime a node runs in. The model is the node's real collaborator (`ctx.llm`); nothing here replaces a name in another module.
# meiva:link meiva_harness/agent/graph/llm/docs/llm.md
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Literal

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessageChunk, AnyMessage, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from langgraph.types import Command
from pydantic import Field, SkipValidation, TypeAdapter

from base.clock.tests.fakes import system_clock
from base.clock.tests.seeded_rng import seeded_rng
from base.host.boundary.json_values import is_object_list
from base.host.env.tests.configuration import defaults, fixture_slices
from base.lm.usage.reading import UsageReading
from base.tests.agent_identity import fixture_identity
from base.tests.agent_ids import agent_uuid
from base.tests.langgraph_views import command_update
from meiva_harness.agent.graph._callbacks import StreamObserver
from meiva_harness.agent.graph.llm.goto import LlmGoto
from meiva_harness.context.turn.progress import TurnProgress
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage_reading import reading_kwargs

# meiva:note
# One step of a scripted try: a chunk to stream, an error to raise, seconds to sleep, "hang" to stop answering for good, or "echo" to stream the tools bound and the messages shown as one chunk.
Step = AIMessageChunk | BaseException | float | Literal["hang", "echo"]


# meiva:note
# The final chunk of a normal answer: stop reason and usage are what the node's validators require of the last chunk.
def end_turn_chunk(text: str = "ok", *, output_tokens: int = 1) -> AIMessageChunk:
    return AIMessageChunk(
        content=text,
        response_metadata={"model_provider": "anthropic", "stop_reason": "end_turn"},
        additional_kwargs=reading_kwargs(UsageReading(1, output_tokens)),
    )


# meiva:note
# The final chunk of an answer that calls a tool: the terminal reason claims the tool call
# the chunk carries, which is what the node's validators require of it.
def tool_call_chunk(name: str = "execute_code") -> AIMessageChunk:
    return AIMessageChunk(
        content="",
        response_metadata={"model_provider": "anthropic", "stop_reason": "tool_use"},
        tool_call_chunks=[
            {"name": name, "args": '{"code": "print(1)"}', "id": "call_1", "index": 0}
        ],
        additional_kwargs=reading_kwargs(UsageReading(1, 1)),
    )


# meiva:note
# Each streaming request plays the next script in `scripts`; what is left in `scripts` afterwards is the number of tries the caller never made. A non-streaming call is a failure of the caller, since the node has no fallback request.
class ScriptedModel(BaseChatModel):
    scripts: SkipValidation[list[Sequence[Step]]] = Field(default_factory=list)
    tools: tuple[str, ...] = ()

    @property
    def _llm_type(self) -> str:
        return "scripted-llm-node-test"

    def bind_tools(self, tools: Sequence[object], **kwargs: object) -> ScriptedModel:
        del kwargs
        names: list[str] = []
        for tool in tools:
            assert isinstance(tool, BaseTool), tool
            names.append(tool.name)
        return self.model_copy(update={"tools": tuple(names)})

    def _generate(self, *args: object, **kwargs: object) -> ChatResult:
        raise NotImplementedError("the llm node streams the model asynchronously")

    async def _agenerate(self, *args: object, **kwargs: object) -> ChatResult:
        raise AssertionError("the llm node made a non-streaming request")

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        del stop, run_manager, kwargs
        for step in self.scripts.pop(0):
            if isinstance(step, AIMessageChunk):
                yield ChatGenerationChunk(message=step)
            elif isinstance(step, BaseException):
                raise step
            elif step == "hang":
                await asyncio.Future[None]()
            elif step == "echo":
                shown = " | ".join(str(message.content) for message in messages)
                yield ChatGenerationChunk(message=AIMessageChunk(content=f"{self.tools}: {shown}"))
            else:
                await asyncio.sleep(step)


def StubHandler() -> StreamObserver:  # noqa: N802
    return StreamObserver(agent_id=agent_uuid(1), turn_progress=TurnProgress())


# meiva:note
# What the llm node returns: the update it writes to the graph state and where the graph goes next.
NodeCommand = Command[LlmGoto]
_ANY_MESSAGE = TypeAdapter[AnyMessage](AnyMessage)


# meiva:note
# The messages the node's Command appends to the conversation, each validated as one of the message classes.
def command_messages(result: NodeCommand) -> list[AnyMessage]:
    messages = command_update(result).get("messages")
    assert is_object_list(messages), messages
    return [_ANY_MESSAGE.validate_python(message) for message in messages]


def llm_runtime(
    llm: BaseChatModel,
    *,
    model_catalog: ModelCatalog,
    pins: Mapping[str, object] | None = None,
) -> Runtime[HarnessContext]:
    return Runtime(
        context=HarnessContext(
            identity=fixture_identity(1),
            llm=llm,
            agent=fixture_slices(pins, default_reader=defaults()),
            catalog=model_catalog,
            clock_factory=system_clock,
            rng=seeded_rng(),
        )
    )
