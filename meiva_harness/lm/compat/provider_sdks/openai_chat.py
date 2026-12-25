"""The chat models on OpenAI's protocols, with usage kept apart from the reply."""

from __future__ import annotations

from copy import copy
from typing import Protocol, Self, TypeGuard

from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import BaseChatOpenAI

from base.host.boundary.untyped import object_of
from meiva_harness.lm.compat.provider_sdks.billed_chat import BilledChat
from meiva_harness.lm.compat.provider_sdks.usage_frames import UsageReport, openai_client_for


class _ChatNamespace(Protocol):
    @property
    def completions(self) -> object: ...


class _OpenAIClient(Protocol):
    @property
    def chat(self) -> _ChatNamespace: ...

    def with_options(self) -> Self: ...


def _is_openai_client(client: object) -> TypeGuard[_OpenAIClient]:
    chat = object_of(getattr, client, "chat", None)
    return (
        callable(object_of(getattr, client, "with_options", None))
        and chat is not None
        and hasattr(chat, "completions")
    )


def openai_model_for[ModelT: BaseChatOpenAI](model: ModelT, report: UsageReport) -> ModelT:
    """`model` for one call, whose usage goes to `report`. A model without a client keeps None."""
    call = copy(model)
    root_client = object_of(getattr, model, "root_client")
    if root_client is not None:
        if not _is_openai_client(root_client):
            raise TypeError(f"{type(model).__name__}.root_client is not an OpenAI client")
        derived = openai_client_for(root_client, report)
        call.root_client = derived
        call.client = derived.chat.completions
    root_async_client = object_of(getattr, model, "root_async_client")
    if root_async_client is not None:
        if not _is_openai_client(root_async_client):
            raise TypeError(f"{type(model).__name__}.root_async_client is not an OpenAI client")
        derived_async = openai_client_for(root_async_client, report)
        call.root_async_client = derived_async
        call.async_client = derived_async.chat.completions
    return call


class OpenAIChat(BilledChat, ChatOpenAI):
    def _reporting_to(self, report: UsageReport) -> Self:
        return openai_model_for(self, report)
