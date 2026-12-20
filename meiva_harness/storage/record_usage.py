"""Translate MH-owned stored messages into normalized model call evidence."""

from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime

from langchain_core.messages import AIMessage, BaseMessage

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.host.boundary.json_values import is_object_dict
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl
from meiva_harness.lm.content import message_addl_kwargs
from meiva_harness.lm.reasoning import extract_reasoning_tokens
from meiva_harness.lm.usage.tokens import tally_tokens


def committed_usage(
    messages: Iterable[tuple[int | None, BaseMessage]],
    *,
    session_id: str,
    ended_at: datetime,
    vendor: Callable[[str], str | None],
) -> tuple[CallUsage, ...]:
    calls: dict[str, CallUsage] = {}
    for index, (inbox_id, message) in enumerate(messages):
        if isinstance(message, AIMessage):
            call = _meiva_harness_ai_usage_row(
                message,
                session_id=session_id,
                inbox_id=inbox_id,
                seq=index,
                fallback_model=None,
                fallback_time=ended_at,
                vendor=vendor,
            )
            if call is not None:
                _ = calls.setdefault(call.call_id, call)
    return tuple(calls.values())


def _extract_meiva_harness_tokens(
    msg: AIMessage,
) -> tuple[int, int, int | None, Mapping[str, object]] | None:
    usage_meta = msg.usage_metadata
    if not usage_meta:
        return None
    try:
        in_total, out_total, cache_read = tally_tokens([msg])
    except KeyError:
        in_total = usage_meta.get("input_tokens", 0) or 0
        out_total = usage_meta.get("output_tokens", 0) or 0
        cache_read = (usage_meta.get("input_token_details") or {}).get("cache_read", 0) or 0
    if in_total is None or out_total is None:
        return None
    details = usage_meta.get("input_token_details")
    details_map = details if is_object_dict(details) else {}
    metered_cache = (
        cache_read
        if any(key == "cache_read" or key.endswith("_cache_read") for key in details_map)
        else None
    )
    return in_total, out_total, metered_cache, details_map


def _meiva_harness_ai_usage_row(
    msg: AIMessage,
    *,
    session_id: str,
    inbox_id: int | None,
    seq: int,
    fallback_model: str | None,
    fallback_time: datetime,
    vendor: Callable[[str], str | None],
) -> CallUsage | None:
    addl = message_addl_kwargs(msg)
    stamped = addl.get("meiva_usage")
    if is_object_dict(stamped):
        return _from_stamped_meiva_harness(
            stamped,
            msg=msg,
            session_id=session_id,
            inbox_id=inbox_id,
            seq=seq,
            fallback_model=fallback_model,
            fallback_time=fallback_time,
        )
    extracted = _extract_meiva_harness_tokens(msg)
    if extracted is None:
        return None
    in_total, out_total, metered_cache, details_map = extracted
    raw_model = _response_model(msg) or fallback_model
    ttl = default_write_ttl(vendor(raw_model) if raw_model else None)
    w5m, w1h, w30m = cache_write_tokens(details_map, default_ttl=ttl)
    reasoning = extract_reasoning_tokens(msg.usage_metadata, content=msg.content)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    call_id = _meiva_harness_call_id(msg, session_id=session_id, inbox_id=inbox_id, seq=seq)
    return CallUsage(
        call_id=call_id,
        inbox_id=inbox_id,
        occurred_at=fallback_time,
        model=raw_model,
        tokens_in=in_total,
        tokens_out=out_total,
        tokens_reasoning=reasoning,
        cache_read=metered_cache,
        cache_write_5m=w5m,
        cache_write_1h=w1h,
        cache_write_30m=w30m,
        cost_usd=None,
    )


def _from_stamped_meiva_harness(
    stamped: dict[str, object],
    *,
    msg: AIMessage,
    session_id: str,
    inbox_id: int | None,
    seq: int,
    fallback_model: str | None,
    fallback_time: datetime,
) -> CallUsage:
    raw_call_id = stamped.get("call_id")
    call_id = (
        raw_call_id
        if isinstance(raw_call_id, str) and raw_call_id
        else _meiva_harness_call_id(msg, session_id=session_id, inbox_id=inbox_id, seq=seq)
    )
    raw_ts = stamped.get("occurred_at")
    occurred_at = (
        datetime.fromisoformat(raw_ts) if isinstance(raw_ts, str) else None
    ) or fallback_time
    raw_model = stamped.get("model")
    model = raw_model if isinstance(raw_model, str) and raw_model else (fallback_model or "")
    tin = _int_val(stamped.get("in_total"))
    tout = _int_val(stamped.get("out_total"))
    reasoning = _int_val(stamped.get("reasoning"))
    raw_cache = stamped.get("cache_read")
    cache_read = (
        raw_cache if isinstance(raw_cache, int) and not isinstance(raw_cache, bool) else None
    )
    w5m = _int_val(stamped.get("cache_write_5m"))
    w1h = _int_val(stamped.get("cache_write_1h"))
    w30m = _int_val(stamped.get("cache_write_30m"))
    raw_cost = stamped.get("cost_usd")
    cost = (
        float(raw_cost)
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool)
        else None
    )
    return CallUsage(
        call_id=call_id,
        inbox_id=inbox_id,
        occurred_at=occurred_at if occurred_at.tzinfo else occurred_at.replace(tzinfo=UTC),
        model=model,
        tokens_in=tin,
        tokens_out=tout,
        tokens_reasoning=reasoning,
        cache_read=cache_read,
        cache_write_5m=w5m,
        cache_write_1h=w1h,
        cache_write_30m=w30m,
        cost_usd=cost,
    )


def _meiva_harness_call_id(
    msg: AIMessage, *, session_id: str, inbox_id: int | None, seq: int
) -> str:
    if isinstance(msg.id, str) and msg.id:
        return f"meiva:{session_id}:{msg.id}"
    return f"meiva:{session_id}:{inbox_id}:{seq}"


def _response_model(msg: AIMessage) -> str | None:
    meta = msg.response_metadata
    if is_object_dict(meta):
        for key in ("model_name", "model"):
            value = meta.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _int_val(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0
