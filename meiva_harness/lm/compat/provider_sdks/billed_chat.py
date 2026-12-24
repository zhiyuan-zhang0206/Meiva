"""The chat model that puts the reading of a call's usage on its reply.

A provider's chat class mixes this in and says how one call reports its usage: a copy of the model
whose SDK clients take usage out of their frames (`usage_frames.py`). The reading reaches a whole
reply directly and a streamed one as one more chunk without content.
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import AsyncIterator, Iterator
from typing import TYPE_CHECKING, Self

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult

from meiva_harness.lm.compat.provider_sdks.usage_frames import UsageReport
from meiva_harness.lm.content import message_addl_kwargs

# meiva:note
# A plain class at run time: pydantic takes a field's default from the first base that has it, so a
# second `BaseChatModel` in front would undo the defaults a provider's class sets.
_Base = BaseChatModel if TYPE_CHECKING else object


def _with_reading(result: ChatResult, report: UsageReport) -> ChatResult:
    if result.generations:
        message_addl_kwargs(result.generations[0].message).update(report.kwargs())
    return result


def _reading_chunks(report: UsageReport) -> Iterator[ChatGenerationChunk]:
    if kwargs := report.kwargs():
        yield ChatGenerationChunk(message=AIMessageChunk(content="", additional_kwargs=kwargs))


class BilledChat(_Base):
    @abstractmethod
    def _reporting_to(self, report: UsageReport) -> Self:
        """This model for one call, whose usage goes to `report`."""

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        report = UsageReport()
        call = super(BilledChat, self._reporting_to(report))
        return _with_reading(call._generate(messages, stop, run_manager, **kwargs), report)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        report = UsageReport()
        call = super(BilledChat, self._reporting_to(report))
        return _with_reading(await call._agenerate(messages, stop, run_manager, **kwargs), report)

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> Iterator[ChatGenerationChunk]:
        report = UsageReport()
        call = super(BilledChat, self._reporting_to(report))
        yield from call._stream(messages, stop, run_manager, **kwargs)
        yield from _reading_chunks(report)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        report = UsageReport()
        call = super(BilledChat, self._reporting_to(report))
        async for chunk in call._astream(messages, stop, run_manager, **kwargs):
            yield chunk
        for chunk in _reading_chunks(report):
            yield chunk
