"""`agent.llm.usage.log_llm_usage` field format guard.

Blows up here when LangChain changes the usage_metadata shape — caught earlier than
missing numbers on the dashboard. Consistent across providers: langchain-deepseek /
langchain-anthropic / langchain-openai all plumb cache + reasoning figures into
usage_metadata.{input,output}_token_details.
"""

import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, message_chunk_to_message
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_openai.chat_models.base import (
    _construct_lc_result_from_responses_api,  # pyright: ignore[reportUnknownVariableType]
    _convert_responses_chunk_to_generation_chunk,  # pyright: ignore[reportUnknownVariableType]
)
from openai.types.responses import Response, ResponseCompletedEvent, ResponseCreatedEvent

from agent.llm.usage import log_llm_usage
from base.api_contracts.usage import UsageLedgerConflictError
from base.db import Database
from base.db.usage_ledger import bind_usage_ledger
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from base.host.proc import run_bounded
from base.lm.usage.metering import LlmUsageMeter
from base.log.tests.log_records import LogRecords
from base.packages.plugin_providers import build_model_catalog
from base.paths import meiva_home

_NOW = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module", autouse=True)
def _load_provider_plugins() -> None:
    """Provider vendor attribution needs the plugin registry populated; without
    it `vendor_of_model` returns None, the billing span is skipped, and
    order-dependent failures appear when this module runs standalone."""
    build_model_catalog(home=meiva_home())


def _msgs(records: LogRecords) -> str:
    return "\n".join(r["message"] for r in records)


# meiva:note
# One `extra` figure as a number: the ledger writes these as numbers, and `extras()` hands the
# values back as `object` so an assertion has to say what it expects before comparing.
def _number(extra: Mapping[str, object], key: str) -> float:
    value = extra.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{key} is {type(value).__name__}, not a number")
    return float(value)


def test_deepseek_shape_logs(loguru_records: LogRecords):
    msg = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 1000,
            "output_tokens": 100,
            "total_tokens": 1100,
            "input_token_details": {"cache_read": 800},
            "output_token_details": {"reasoning": 70},
        },
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="deepseek-v4-pro",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    out = _msgs(loguru_records)
    assert "in=1000 cached=800" in out
    assert "(80%)" in out
    assert "out=100 reason=70" in out
    assert "(70%)" in out
    # model goes into extra (not the message string) → PostgresSink writes payload->>'model',
    # dashboard 24h cost groups/prices by it. If the field name drifts, this test goes red.
    assert loguru_records[0]["extra"]["model"] == "deepseek-v4-pro"
    assert loguru_records[0]["extra"]["usage_kind"] == "agent"
    assert loguru_records[0]["extra"]["agent_id"] == 7


def test_anthropic_shape_logs(loguru_records: LogRecords):
    """When usage_metadata has no output_token_details (e.g. no thinking
    enabled), reason=0 is still logged. With ThinkingTokensChatAnthropic,
    thinking-enabled calls surface thinking_tokens as output_token_details.reasoning."""
    msg = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 2000,
            "output_tokens": 50,
            "total_tokens": 2050,
            "input_token_details": {"cache_read": 1500, "cache_creation": 500},
            # no output_token_details
        },
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="claude-opus-5",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    out = _msgs(loguru_records)
    assert "in=2000 cached=1500" in out
    assert "out=50 reason=0" in out


def test_zero_input_no_pct(loguru_records: LogRecords):
    msg = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
        },
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="claude-opus-5",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    out = _msgs(loguru_records)
    assert "in=0" in out
    assert "%" not in out


def test_latency_ms_rides_payload(loguru_records: LogRecords):
    """latency_ms goes into the event payload (extra) so the ops monitor panel
    can read it back — not into the message string. None -> payload null."""
    msg = AIMessage(
        content="",
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="deepseek-v4-pro",
        latency_ms=1234.5,
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    out = _msgs(loguru_records)
    assert "in=100" in out
    assert "latency" not in out  # never in the human-readable line
    assert loguru_records[0]["extra"]["latency_ms"] == 1234.5
    loguru_records.clear()
    second = AIMessage(
        content="",
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    log_llm_usage(
        second,
        agent_id=7,
        model="deepseek-v4-pro",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    assert loguru_records[0]["extra"]["latency_ms"] is None


def test_decode_ms_rides_payload(loguru_records: LogRecords):
    """decode_ms goes into the event payload (extra) — the generation-stage
    TPS panel sums it per bucket — never into the human-readable line.
    None -> payload null (non-streaming fallback / pre-instrumentation rows)."""
    msg = AIMessage(
        content="",
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="deepseek-v4-pro",
        latency_ms=1234.5,
        decode_ms=800.0,
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    out = _msgs(loguru_records)
    assert "in=100" in out
    assert "decode" not in out  # never in the human-readable line
    assert loguru_records[0]["extra"]["decode_ms"] == 800.0
    assert loguru_records[0]["extra"]["latency_ms"] == 1234.5
    loguru_records.clear()
    second = AIMessage(
        content="",
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    log_llm_usage(
        second,
        agent_id=7,
        model="deepseek-v4-pro",
        latency_ms=1234.5,
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    assert loguru_records[0]["extra"]["decode_ms"] is None


def test_usage_has_no_task_attribution(loguru_records: LogRecords) -> None:
    """Task notes do not claim ownership of an agent's token consumption."""
    msg = AIMessage(
        content="", usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="deepseek-v4-pro",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    assert "task_id" not in loguru_records[0]["extra"]


def test_no_usage_metadata_silent(loguru_records: LogRecords):
    msg = AIMessage(content="")
    log_llm_usage(
        msg,
        agent_id=7,
        model="claude-opus-5",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    assert loguru_records == []


def test_price_snapshot_rides_payload(loguru_records: LogRecords):
    """The usage-time price snapshot (user principle, an earlier task): cost_usd
    plus the three per-1M rates ride the event payload at write time, so the
    read side never re-prices against the current catalog. At the fixed
    off-peak instant deepseek-v4-pro is 0.66 / 0.022 / 1.98 USD/M: in=1000
    cached=800 out=100 -> $0.0003476."""
    msg = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 1000,
            "output_tokens": 100,
            "total_tokens": 1100,
            "input_token_details": {"cache_read": 800},
        },
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="deepseek-v4-pro",
        priced_at=datetime(2026, 8, 17, 0, 0, tzinfo=UTC),
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    extra = loguru_records.extras()[0]
    assert _number(extra, "cost_usd") == pytest.approx(0.0003476)
    assert extra["price_miss"] == 0.66
    assert extra["price_hit"] == 0.022
    assert extra["price_out"] == 1.98
    # never in the human-readable line
    assert "cost" not in loguru_records[0]["message"]


def test_log_llm_usage_emits_agent_billing_span(tmp_path: Path) -> None:
    result: subprocess.CompletedProcess[str] = run_bounded(
        [sys.executable, "-I", str(Path(__file__).with_name("billing_usage_child.py")), "priced"],
        env={
            "HOME": str(tmp_path),
            "MEIVA_HOME": str(tmp_path),
            "MEIVA_CONFIG_FETCH": "skip",
            "MEIVA_CONFIG_BOOT": "eager",
            "MEIVA_PROCESS_PROFILE": "agent",
        },
        timeout=60,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_log_llm_usage_skips_billing_when_usage_metadata_is_incomplete(tmp_path: Path) -> None:
    result: subprocess.CompletedProcess[str] = run_bounded(
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("billing_usage_child.py")),
            "incomplete",
        ],
        env={
            "HOME": str(tmp_path),
            "MEIVA_HOME": str(tmp_path),
            "MEIVA_CONFIG_FETCH": "skip",
            "MEIVA_CONFIG_BOOT": "eager",
            "MEIVA_PROCESS_PROFILE": "agent",
        },
        timeout=60,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_price_snapshot_absent_for_unpriced_model(
    loguru_records: LogRecords,
) -> None:
    """A model with no known price emits NO snapshot fields — absent means
    unpriced (the readers count such calls as unpriced_calls instead of
    billing them at 0). A null cost_usd would be ambiguous with a $0 call.
    The warning makes the catalog gap actionable instead of silently accruing
    more unpriced ledger rows."""
    msg = AIMessage(
        content="",
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="no-such-model",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    extra = loguru_records.extras(event="llm_usage")[0]
    assert "cost_usd" not in extra
    assert "price_miss" not in extra
    warnings = loguru_records.messages("WARNING")
    assert len(warnings) == 1
    warning = warnings[0]
    assert "no-such-model" in warning
    assert "base/lm/pricing/pricing_catalog_archive.json" in warning
    assert "plugin price registry" in warning
    [alert] = loguru_records.extras(event="llm_usage_unpriced")
    assert (alert["model"], alert["cause"], alert["missing_classes"]) == (
        "no-such-model",
        "no_price",
        "",
    )


_EVENT_KEYS = (
    "model",
    "in_total",
    "out_total",
    "cache_read",
    "cache_write_5m",
    "cache_write_1h",
    "reasoning",
    "cost_usd",
    "price_miss",
    "price_hit",
    "price_out",
    "price_write_5m",
    "price_write_1h",
    "attribution",
)


def test_message_is_stamped_with_exactly_the_logged_figures(loguru_records: LogRecords):
    msg = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 3000,
            "output_tokens": 80,
            "total_tokens": 3080,
            "input_token_details": {
                "cache_read": 1500,
                "ephemeral_5m_input_tokens": 400,
                "ephemeral_1h_input_tokens": 100,
            },
            "output_token_details": {"reasoning": 20},
        },
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="claude-opus-5",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    event = loguru_records.extras()[0]
    stamped = object_mapping(msg.additional_kwargs).get("meiva_usage")
    assert is_object_dict(stamped)
    assert _number(stamped, "cost_usd") > 0
    assert (stamped["cache_write_5m"], stamped["cache_write_1h"]) == (400, 100)
    for key in _EVENT_KEYS:
        assert stamped.get(key) == event.get(key), key
    assert set(stamped) <= set(_EVENT_KEYS) | {"unpriced"}


def test_non_agent_logging_does_not_stamp(loguru_records: LogRecords):
    from base.lm.usage import log_usage_from_message

    msg = AIMessage(
        content="",
        usage_metadata={"input_tokens": 10, "output_tokens": 1, "total_tokens": 11},
    )
    log_usage_from_message(
        msg,
        "claude-opus-5",
        usage_kind="label",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    assert "meiva_usage" not in msg.additional_kwargs


def test_main_conversation_usage_refuses_missing_identity() -> None:
    msg = AIMessage(
        content="", usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    )
    unchecked = cast(Callable[..., object], log_llm_usage)
    with pytest.raises(TypeError, match="agent_id"):
        unchecked(
            msg,
            model="deepseek-v4-pro",
            catalog=build_model_catalog(home=meiva_home()),
            now=_NOW,
        )
    with pytest.raises(ValueError, match="explicit agent id"):
        unchecked(
            msg,
            model="deepseek-v4-pro",
            agent_id=None,
            catalog=build_model_catalog(home=meiva_home()),
            now=_NOW,
        )


@pytest.mark.parametrize("cached", [None, 0, 800])
def test_missing_cache_metering_differs_from_a_measured_zero(
    cached: int | None, loguru_records: LogRecords
) -> None:
    msg = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 1000,
            "output_tokens": 10,
            "total_tokens": 1010,
            "input_token_details": {} if cached is None else {"cache_read": cached},
        },
    )
    log_llm_usage(
        msg,
        agent_id=7,
        model="deepseek-v4-pro",
        catalog=build_model_catalog(home=meiva_home()),
        now=_NOW,
    )
    extra = loguru_records.extras(event="llm_usage")[0]
    message = loguru_records.messages()[-1]
    assert extra["in_total"] == 1000
    assert _number(extra, "cost_usd") > 0
    if cached is None:
        assert "cache_read" not in extra
        assert "cache_write_5m" not in extra
        assert "cached=" not in message
    else:
        assert extra["cache_read"] == cached
        assert f"cached={cached}" in message


def _usage_message(request_id: str | None = None, *, tokens: int = 100) -> AIMessage:
    return AIMessage(
        content="reply",
        response_metadata={"request_id": request_id} if request_id is not None else {},
        usage_metadata={"input_tokens": tokens, "output_tokens": 10, "total_tokens": tokens + 10},
    )


def test_provider_request_replay_preserves_first_report(database: Database) -> None:
    home = meiva_home()
    ledger = bind_usage_ledger(lambda: database, lambda: "test", home)
    catalog = replace(build_model_catalog(home=home), usage_ledger=lambda: ledger)
    later = _NOW + timedelta(days=1)
    log_llm_usage(
        _usage_message("request-1"), "deepseek-v4-pro", agent_id=7, catalog=catalog, now=_NOW
    )
    log_llm_usage(
        _usage_message("request-1"), "deepseek-v4-pro", agent_id=7, catalog=catalog, now=later
    )
    log_llm_usage(
        _usage_message("request-2"), "deepseek-v4-pro", agent_id=7, catalog=catalog, now=later
    )
    with pytest.raises(UsageLedgerConflictError):
        log_llm_usage(
            _usage_message("request-1", tokens=101),
            "deepseek-v4-pro",
            agent_id=7,
            catalog=catalog,
            now=later,
        )
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT provider_request_id, occurred_at, tokens_in FROM llm_usage_ledger "
            "WHERE agent_id = 7 ORDER BY provider_request_id"
        ).fetchall()
    assert rows == [("request-1", _NOW, 100), ("request-2", later, 100)]


def test_callback_replay_of_rebuilt_result_preserves_first_report(
    database: Database,
) -> None:
    home = meiva_home()
    ledger = bind_usage_ledger(lambda: database, lambda: "test", home)
    catalog = replace(build_model_catalog(home=home), usage_ledger=lambda: ledger)
    run_id = uuid4()
    later = _NOW + timedelta(days=1)
    instants = iter((_NOW, later, later))
    meter = LlmUsageMeter(model="deepseek-v4-pro", catalog=catalog, now=lambda: next(instants))
    for uid in (run_id, run_id, uuid4()):
        meter.on_llm_end(
            LLMResult(generations=[[ChatGeneration(message=_usage_message())]]), run_id=uid
        )
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT occurred_at, tokens_in FROM llm_usage_ledger ORDER BY occurred_at"
        ).fetchall()
    assert rows == [(_NOW, 100), (later, 100)]


def _openai_responses_message(response_id: str, *, stream: bool) -> AIMessage:
    response = Response.model_construct(
        id=response_id,
        object="response",
        created_at=0,
        model="gpt-6.1-sol",
        status="completed",
        output=[],
        service_tier="default",
        usage={
            "input_tokens": 100,
            "output_tokens": 10,
            "total_tokens": 110,
            "input_tokens_details": {"cached_tokens": 60},
            "output_tokens_details": {"reasoning_tokens": 4},
        },
    )
    if stream:
        created = ResponseCreatedEvent.model_construct(
            type="response.created", sequence_number=0, response=response
        )
        completed = ResponseCompletedEvent.model_construct(
            type="response.completed", sequence_number=1, response=response
        )
        _, _, _, first = _convert_responses_chunk_to_generation_chunk(created, 0, 0, 0)
        _, _, _, last = _convert_responses_chunk_to_generation_chunk(completed, 0, 0, 0)
        assert first is not None and last is not None
        message = message_chunk_to_message(first.message + last.message)
    else:
        message = _construct_lc_result_from_responses_api(response).generations[0].message
    assert isinstance(message, AIMessage)
    return message


@pytest.mark.parametrize("stream", (False, True))
def test_openai_responses_replay_uses_the_provider_receipt(
    database: Database, stream: bool
) -> None:
    home = meiva_home()
    ledger = bind_usage_ledger(lambda: database, lambda: "test", home)
    catalog = replace(build_model_catalog(home=home), usage_ledger=lambda: ledger)
    later = _NOW + timedelta(seconds=2)
    for receipt, when in (("resp_first", _NOW), ("resp_first", later), ("resp_second", later)):
        message = _openai_responses_message(receipt, stream=stream)
        assert message.response_metadata["id"] == receipt
        assert "request_id" not in message.response_metadata
        message.id = str(uuid4())
        log_llm_usage(message, "gpt-6.1-sol", agent_id=7, catalog=catalog, now=when)
    with database.connect() as conn:
        rows = conn.execute(
            "SELECT provider_request_id, occurred_at, tokens_in FROM llm_usage_ledger "
            "WHERE agent_id = 7 ORDER BY provider_request_id"
        ).fetchall()
    assert rows == [("resp_first", _NOW, 100), ("resp_second", later, 100)]
