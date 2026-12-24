# meiva:note
# Direct `build_chat_model(...).invoke()` calls write one llm_usage row. These
# tests drive the real factory through its documented MEIVA_LLM_OVERRIDE seam and assert on
# the emitted loguru event - the same record the process's log file stores.
# meiva:link meiva_harness/lm/usage/README.md

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from loguru import logger

from base.host.env.tests.configuration import model_overrides
from base.lm.pricing import Unpriced
from base.lm.provider_keys import ProviderKeys
from base.lm.usage.reading import UsageReading
from base.log.tests.log_records import LogRecords
from base.telemetry import process_state
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model
from meiva_harness.lm.usage import log_usage_from_message, metering
from meiva_harness.lm.usage_reading import reading_kwargs

_MODEL = "deepseek-flash"
_USAGE = UsageReading(1_000, 100)
_OVERRIDE_PATH = "tests._direct_metering_chat_model:build"


def _fresh(answer: AIMessage) -> AIMessage:
    return AIMessage(content=answer.content, additional_kwargs=dict(answer.additional_kwargs))


class _DirectChatModel(BaseChatModel):
    answer: AIMessage
    streamed: bool = False

    @property
    def _llm_type(self) -> str:
        return "direct-metering-test"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=_fresh(self.answer))])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        if self.streamed:
            yield ChatGenerationChunk(
                message=AIMessageChunk(content="ok", additional_kwargs=reading_kwargs(_USAGE))
            )


def _install_override_module(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    module = types.ModuleType("tests._direct_metering_chat_model")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


def _build(
    monkeypatch: pytest.MonkeyPatch,
    catalog: ModelCatalog,
    *,
    meter: bool = True,
    streamed: bool = False,
) -> tuple[BaseChatModel, _DirectChatModel]:
    module = _install_override_module(monkeypatch)
    raw = _DirectChatModel(
        answer=AIMessage(content="ok", additional_kwargs=reading_kwargs(_USAGE)), streamed=streamed
    )

    def _override_build(_model: str, *, agent_id: int | None) -> _DirectChatModel:
        return raw

    module.__dict__["build"] = _override_build
    built = build_chat_model(
        _MODEL,
        catalog=catalog,
        keys=ProviderKeys({}),
        llm_override=_OVERRIDE_PATH,
        overrides=model_overrides(),
        meter=meter,
    )
    return built, raw


def _usage_rows(records: LogRecords) -> list[dict[str, Any]]:
    return records.events("llm_usage")


def test_a_direct_call_writes_one_priced_usage_row(
    monkeypatch: pytest.MonkeyPatch, loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    llm, _ = _build(monkeypatch, model_catalog)
    monkeypatch.setitem(process_state, "agent_id", 6202)

    llm.invoke([HumanMessage("hello")])

    [row] = _usage_rows(loguru_records)
    extra = row["extra"]
    assert extra["agent_id"] == 6202
    assert extra["attribution"] == "process"
    assert extra["usage_kind"] == metering.DIRECT_USAGE_KIND == "direct"
    assert extra["model"] == _MODEL
    assert (extra["in_total"], extra["out_total"]) == (1_000, 100)
    assert extra["calls"] == 1
    assert extra["cost_usd"] > 0


def test_a_call_without_process_identity_is_marked_unattributed(
    monkeypatch: pytest.MonkeyPatch, loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    llm, _ = _build(monkeypatch, model_catalog)
    monkeypatch.setitem(process_state, "agent_id", None)

    with logger.contextualize(agent_id="-"):
        llm.invoke([HumanMessage("hello")])

    [row] = _usage_rows(loguru_records)
    assert row["extra"]["attribution"] == "unattributed"
    assert row["extra"]["agent_id"] == "-"


def test_a_caller_that_logs_the_same_response_does_not_double_count(
    monkeypatch: pytest.MonkeyPatch, loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    llm, _ = _build(monkeypatch, model_catalog)

    response = llm.invoke([HumanMessage("hello")])
    log_usage_from_message(
        response,
        _MODEL,
        usage_kind="chat",
        catalog=model_catalog,
        now=datetime(2026, 8, 17, tzinfo=UTC),
    )

    assert len(_usage_rows(loguru_records)) == 1
    assert response.additional_kwargs["meiva_usage"]["model"] == _MODEL


def test_a_tool_bound_model_is_metered_through_the_binding(
    monkeypatch: pytest.MonkeyPatch, loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    llm, _ = _build(monkeypatch, model_catalog)

    tool: dict[str, Any] = {
        "type": "function",
        "function": {"name": "execute_code", "parameters": {}},
    }
    llm.bind(tools=[tool]).invoke([HumanMessage("hello")])

    assert len(_usage_rows(loguru_records)) == 1


def test_meter_false_leaves_the_row_to_the_caller(
    monkeypatch: pytest.MonkeyPatch, loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    llm, _ = _build(monkeypatch, model_catalog, meter=False)

    llm.invoke([HumanMessage("hello")])

    assert _usage_rows(loguru_records) == []
    assert not llm.callbacks


def test_unmeter_strips_a_meter_from_an_injected_build(
    monkeypatch: pytest.MonkeyPatch, loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    llm, _ = _build(monkeypatch, model_catalog)

    assert metering.unmeter(llm) is llm
    llm.invoke([HumanMessage("hello")])

    assert _usage_rows(loguru_records) == []


def test_a_streamed_call_is_metered_once(
    monkeypatch: pytest.MonkeyPatch, loguru_records: LogRecords, model_catalog: ModelCatalog
) -> None:
    llm, _ = _build(monkeypatch, model_catalog, streamed=True)

    assert list(llm.stream([HumanMessage("hello")]))

    [row] = _usage_rows(loguru_records)
    assert row["extra"]["out_total"] == 100


@pytest.mark.parametrize(
    ("kept", "cause"),
    [
        ({}, "no_usage"),
        (reading_kwargs(Unpriced("bad_usage", "contradictory token counts")), "bad_usage"),
    ],
)
def test_a_direct_call_that_cannot_be_priced_answers_and_is_booked_unpriced(
    kept: dict[str, object],
    cause: str,
    monkeypatch: pytest.MonkeyPatch,
    loguru_records: LogRecords,
    model_catalog: ModelCatalog,
) -> None:
    llm, raw = _build(monkeypatch, model_catalog)
    raw.answer = AIMessage(content="ok", additional_kwargs=kept)

    assert llm.invoke([HumanMessage("hello")]).content == "ok"

    [row] = _usage_rows(loguru_records)
    assert (row["extra"]["unpriced"], row["extra"]["unpriced_cause"]) == (1, cause)
    assert "cost_usd" not in row["extra"]
    [warning] = loguru_records.events("llm_usage_unpriced")
    assert warning["level"].name == "WARNING"
