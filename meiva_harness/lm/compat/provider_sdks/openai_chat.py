"""The chat models on OpenAI's protocols, with usage kept apart from the reply."""

from __future__ import annotations

from copy import copy
from typing import Self

from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import BaseChatOpenAI

from meiva_harness.lm.compat.provider_sdks.billed_chat import BilledChat
from meiva_harness.lm.compat.provider_sdks.usage_frames import UsageReport, openai_client_for


def openai_model_for[ModelT: BaseChatOpenAI](model: ModelT, report: UsageReport) -> ModelT:
    """`model` for one call, whose usage goes to `report`. A model without a client keeps None."""
    call = copy(model)
    if model.root_client is not None:
        call.root_client = openai_client_for(model.root_client, report)
        call.client = call.root_client.chat.completions
    if model.root_async_client is not None:
        call.root_async_client = openai_client_for(model.root_async_client, report)
        call.async_client = call.root_async_client.chat.completions
    return call


class OpenAIChat(BilledChat, ChatOpenAI):
    def _reporting_to(self, report: UsageReport) -> Self:
        return openai_model_for(self, report)
