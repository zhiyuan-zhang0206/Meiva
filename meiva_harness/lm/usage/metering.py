# meiva:note
# Every provider call a directly built chat model makes writes one llm_usage row, priced by
# the same `log_usage_from_message` the turn loop and the shared request helpers use. A
# worker that built a model and called it directly used to spend money with no row at all.
# Attribution is the process identity bound at telemetry startup; a process without one records
# `unattributed` and a NULL agent id rather than guessing an owner.
# meiva:link meiva_harness/lm/usage/README.md

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler, BaseCallbackManager, Callbacks
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import LLMResult

from base.telemetry import process_now
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage import UsageOptions, log_usage_from_message
from meiva_harness.lm.usage_reading import usage_record

__all__ = ["DIRECT_USAGE_KIND", "LlmUsageMeter", "install_usage_meter", "unmeter"]

DIRECT_USAGE_KIND = "direct"


class LlmUsageMeter(BaseCallbackHandler):
    def __init__(
        self,
        *,
        model: str,
        catalog: ModelCatalog,
        now: Callable[[], datetime] = process_now,
    ) -> None:
        super().__init__()
        self._model = model
        self._catalog = catalog
        self._now = now
        self._started: dict[UUID, float] = {}
        self._lock = threading.Lock()

    def on_chat_model_start(
        self,
        serialized: dict[str, object],  # noqa: ARG002
        messages: list[list[BaseMessage]],  # noqa: ARG002
        *,
        run_id: UUID,
        **kwargs: object,  # noqa: ARG002
    ) -> None:
        # meiva:note
        # The call start, kept per run id so `on_llm_end` reports `latency_ms` for the one
        # provider call that ended.
        # meiva:link meiva_harness/lm/usage/README.md
        with self._lock:
            self._started[run_id] = time.monotonic()

    def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: UUID,
        **kwargs: object,  # noqa: ARG002
    ) -> None:
        # meiva:note
        # One completed call can return several generations (batch / generate); each becomes its
        # own row, and a message the meter stamps cannot be logged again by its caller.
        # meiva:link meiva_harness/lm/usage/README.md
        with self._lock:
            started = self._started.pop(run_id, None)
        latency_ms = None if started is None else (time.monotonic() - started) * 1_000.0
        for generations in response.generations:
            messages = [
                message
                for generation in generations
                if isinstance(message := getattr(generation, "message", None), AIMessage)
            ]
            if messages:
                log_usage_from_message(
                    next((m for m in messages if usage_record(m)), messages[0]),
                    self._model,
                    catalog=self._catalog,
                    usage_kind=DIRECT_USAGE_KIND,
                    options=UsageOptions.metered(latency_ms),
                    now=self._now(),
                )


def install_usage_meter(
    model: BaseChatModel,
    *,
    model_name: str,
    catalog: ModelCatalog,
) -> BaseChatModel:
    if _meter_of(model) is not None:
        return model
    meter = LlmUsageMeter(model=model_name, catalog=catalog)
    callbacks: Callbacks = model.callbacks
    if callbacks is None:
        model.callbacks = [meter]
    elif isinstance(callbacks, list):
        model.callbacks = [*callbacks, meter]
    else:
        callbacks.add_handler(meter, inherit=True)
    return model


def unmeter(model: BaseChatModel) -> BaseChatModel:
    callbacks: Callbacks | None = getattr(model, "callbacks", None)
    if isinstance(callbacks, list):
        kept = [handler for handler in callbacks if not isinstance(handler, LlmUsageMeter)]
        if len(kept) != len(callbacks):
            model.callbacks = kept
    elif isinstance(callbacks, BaseCallbackManager):
        for handler in list(callbacks.handlers):
            if isinstance(handler, LlmUsageMeter):
                callbacks.remove_handler(handler)
    return model


def _meter_of(model: BaseChatModel) -> LlmUsageMeter | None:
    callbacks: Callbacks | None = getattr(model, "callbacks", None)
    if isinstance(callbacks, list):
        return next((h for h in callbacks if isinstance(h, LlmUsageMeter)), None)
    if isinstance(callbacks, BaseCallbackManager):
        return next((h for h in callbacks.handlers if isinstance(h, LlmUsageMeter)), None)
    return None
