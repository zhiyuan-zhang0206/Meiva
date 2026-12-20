from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage

from base.api_contracts.web.statistics import (
    AgentCost,
    AgentInspectStatistics,
    StatsWindowHours,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.content import message_addl_kwargs
from base.lm.pricing import PriceBook, tally_tokens
from base.lm.pricing.archive import load_archive
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl
from base.lm.reasoning import extract_reasoning_tokens
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import (
    HostUsageRow,
    price_usage_row,
)
from services.agent_runner.agent_host.invocation.settlement.usage_rows import (
    iso_utc,
)

from ..host_db import parse_utc_iso

_log = logging.getLogger(__name__)

_ROLLUP_SELECT = """
SELECT
    COALESCE(SUM(calls), 0),
    COALESCE(SUM(tokens_in), 0),
    COALESCE(SUM(tokens_out), 0),
    COALESCE(SUM(tokens_reasoning), 0),
    COALESCE(SUM(cache_read), 0),
    COALESCE(SUM(CASE WHEN cache_read IS NOT NULL THEN tokens_in ELSE 0 END), 0),
    COALESCE(SUM(CASE WHEN priced = 1 AND billing_mode = 'subscription' THEN cost_usd ELSE 0.0 END), 0.0),
    COALESCE(SUM(CASE WHEN priced = 1 AND billing_mode = 'api' THEN cost_usd ELSE 0.0 END), 0.0),
    COALESCE(SUM(CASE WHEN priced = 0 AND billing_mode = 'subscription' THEN calls ELSE 0 END), 0),
    COALESCE(SUM(CASE WHEN priced = 0 AND billing_mode = 'api' THEN calls ELSE 0 END), 0)
FROM host_llm_usage_ledger
"""


def _table_exists(conn: Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def earliest_activity_time(conn: Connection) -> datetime | None:
    candidates: list[datetime] = []
    if _table_exists(conn, "host_llm_usage_ledger"):
        match object_of(
            conn.execute("SELECT MIN(occurred_at) FROM host_llm_usage_ledger").fetchone
        ):
            case (str() as raw,) if (parsed := parse_utc_iso(raw)) is not None:
                candidates.append(parsed)
            case _:
                pass
    if _table_exists(conn, "host_projected_turns"):
        match object_of(conn.execute("SELECT MIN(started_at) FROM host_projected_turns").fetchone):
            case (str() as raw,) if (parsed := parse_utc_iso(raw)) is not None:
                candidates.append(parsed)
            case _:
                pass
    return min(candidates) if candidates else None


def query_usage_window(
    conn: Connection,
    *,
    now: datetime,
    hours: int | None,
    created_at: datetime | None = None,
) -> tuple[AgentCost, int | None]:
    now_utc = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    applied = _applied_window_hours(hours, now=now_utc, created_at=created_at)
    if not _table_exists(conn, "host_llm_usage_ledger"):
        return _empty_cost(), applied

    if hours is None:
        raw = object_of(conn.execute(_ROLLUP_SELECT).fetchone)
    elif hours == StatsWindowHours.M5:
        cutoff = iso_utc(now_utc - timedelta(minutes=5))
        raw = object_of(
            conn.execute(f"{_ROLLUP_SELECT} WHERE occurred_at >= ?", (cutoff,)).fetchone
        )
    else:
        cutoff = iso_utc(now_utc - timedelta(hours=hours))
        raw = object_of(
            conn.execute(f"{_ROLLUP_SELECT} WHERE occurred_at >= ?", (cutoff,)).fetchone
        )

    match raw:
        case (
            int() as calls,
            int() as tin,
            int() as tout,
            int() as reasoning,
            int() as cached,
            int() as cache_input,
            (int() | float()) as sub_cost,
            (int() | float()) as api_cost,
            int() as unpriced_sub,
            int() as unpriced_api,
        ):
            sub_val = round(max(0.0, float(sub_cost)), 6)
            api_val = round(max(0.0, float(api_cost)), 6)
            total_val = round(sub_val + api_val, 6)
            cache_hit_pct = (
                round(min(100.0, max(0.0, cached / cache_input * 100.0)), 2)
                if cache_input > 0
                else None
            )
            return (
                AgentCost(
                    cost_usd=total_val,
                    cost_usd_api=api_val,
                    cost_usd_subscription=sub_val,
                    unpriced_calls=unpriced_sub + unpriced_api,
                    unpriced_calls_api=unpriced_api,
                    unpriced_calls_subscription=unpriced_sub,
                    llm_calls=calls,
                    incomplete_usage_reports=0,
                    tokens_in=tin,
                    tokens_out=tout,
                    tokens_cached=cached,
                    tokens_reasoning=reasoning,
                    cache_hit_pct=cache_hit_pct,
                ),
                applied,
            )
        case _:
            return _empty_cost(), applied


def _applied_window_hours(
    hours: int | None, *, now: datetime, created_at: datetime | None
) -> int | None:
    if hours is None:
        return None
    if hours == StatsWindowHours.M5:
        return 0
    if created_at is None:
        return hours
    created_utc = (
        created_at.replace(tzinfo=UTC) if created_at.tzinfo is None else created_at.astimezone(UTC)
    )
    age_seconds = max(0.0, (now - created_utc).total_seconds())
    age_hours = max(1, int(age_seconds // 3600))
    return min(hours, age_hours)


def _empty_cost() -> AgentCost:
    return AgentCost(
        cost_usd=0.0,
        cost_usd_api=0.0,
        cost_usd_subscription=0.0,
        unpriced_calls=0,
        unpriced_calls_api=0,
        unpriced_calls_subscription=0,
        llm_calls=0,
        incomplete_usage_reports=0,
        tokens_in=0,
        tokens_out=0,
        tokens_cached=0,
        tokens_reasoning=0,
        cache_hit_pct=None,
    )


def extract_meiva_harness_messages_usage(
    messages: Sequence[BaseMessage],
    *,
    session_id: str,
    inbox_id: int,
    prices: PriceBook,
    fallback_model: str | None,
    fallback_time: datetime,
) -> tuple[HostUsageRow, ...]:
    turn_messages = _slice_meiva_harness_turn_messages(messages, inbox_id)
    rows: list[HostUsageRow] = []
    for seq, msg in enumerate(turn_messages):
        if not isinstance(msg, AIMessage):
            continue
        row = _meiva_harness_ai_usage_row(
            msg,
            session_id=session_id,
            inbox_id=inbox_id,
            seq=seq,
            fallback_model=fallback_model,
            fallback_time=fallback_time,
            prices=prices,
        )
        if row is not None:
            rows.append(row)
    return tuple(rows)


def _slice_meiva_harness_turn_messages(
    messages: Sequence[BaseMessage], inbox_id: int
) -> list[BaseMessage]:
    start: int | None = None
    for index, msg in enumerate(messages):
        addl = message_addl_kwargs(msg)
        if addl.get("meiva_inbound_id") == inbox_id:
            start = index + 1
    if start is None:
        return []
    result: list[BaseMessage] = []
    for msg in messages[start:]:
        addl = message_addl_kwargs(msg)
        other_id = addl.get("meiva_inbound_id")
        if other_id is not None and other_id != inbox_id:
            break
        result.append(msg)
    return result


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
    inbox_id: int,
    seq: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> HostUsageRow | None:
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
            prices=prices,
        )
    extracted = _extract_meiva_harness_tokens(msg)
    if extracted is None:
        return None
    in_total, out_total, metered_cache, details_map = extracted
    raw_model = _response_model(msg) or fallback_model
    ttl = default_write_ttl(prices.vendor(raw_model) if raw_model else None)
    w5m, w1h, w30m = cache_write_tokens(details_map, default_ttl=ttl)
    reasoning = extract_reasoning_tokens(msg.usage_metadata, content=msg.content)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    call_id = _meiva_harness_call_id(msg, session_id=session_id, inbox_id=inbox_id, seq=seq)
    return price_usage_row(
        call_id=call_id,
        turn_inbox_id=inbox_id,
        occurred_at=fallback_time,
        source="meiva",
        raw_model=raw_model,
        calls=1,
        tokens_in=in_total,
        tokens_out=out_total,
        tokens_reasoning=reasoning,
        cache_read=metered_cache,
        cache_write_5m=w5m,
        cache_write_1h=w1h,
        cache_write_30m=w30m,
        prices=prices,
        has_tokens=in_total > 0 or out_total > 0,
    )


def _from_stamped_meiva_harness(
    stamped: dict[str, object],
    *,
    msg: AIMessage,
    session_id: str,
    inbox_id: int,
    seq: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> HostUsageRow:
    raw_call_id = stamped.get("call_id")
    call_id = (
        raw_call_id
        if isinstance(raw_call_id, str) and raw_call_id
        else _meiva_harness_call_id(msg, session_id=session_id, inbox_id=inbox_id, seq=seq)
    )
    raw_ts = stamped.get("occurred_at")
    occurred_at = (parse_utc_iso(raw_ts) if isinstance(raw_ts, str) else None) or fallback_time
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
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
        return HostUsageRow(
            call_id=call_id,
            turn_inbox_id=inbox_id,
            occurred_at=(
                occurred_at.astimezone(UTC)
                if occurred_at.tzinfo
                else occurred_at.replace(tzinfo=UTC)
            ),
            billing_mode="api",
            model=model,
            calls=1,
            tokens_in=tin,
            tokens_out=tout,
            tokens_reasoning=reasoning,
            cache_read=cache_read,
            cache_write_5m=w5m,
            cache_write_1h=w1h,
            cache_write_30m=w30m,
            cost_usd=float(raw_cost),
            priced=True,
        )
    return price_usage_row(
        call_id=call_id,
        turn_inbox_id=inbox_id,
        occurred_at=occurred_at,
        source="meiva",
        raw_model=model,
        calls=1,
        tokens_in=tin,
        tokens_out=tout,
        tokens_reasoning=reasoning,
        cache_read=cache_read,
        cache_write_5m=w5m,
        cache_write_1h=w1h,
        cache_write_30m=w30m,
        prices=prices,
        has_tokens=tin > 0 or tout > 0,
    )


def _meiva_harness_call_id(msg: AIMessage, *, session_id: str, inbox_id: int, seq: int) -> str:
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


def default_price_book() -> PriceBook:
    return PriceBook(load_archive(), {})


@dataclass(slots=True)
class HostUsageLedgerService:
    writes: HostLocalWrites
    now: Callable[[], datetime]
    lookup_alias: Callable[[UUID], int | None] | None = None
    prices: PriceBook = field(default_factory=default_price_book)

    def query_activity(
        self,
        agent: UUID,
        *,
        hours: int | None,
        authorize: HostScopeCheck | None = None,
    ) -> AgentInspectStatistics:
        now = self.now()
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            created_at = earliest_activity_time(conn)
            cost, applied = query_usage_window(conn, now=now, hours=hours, created_at=created_at)
        alias = self.lookup_alias(agent) if self.lookup_alias is not None else None
        return AgentInspectStatistics(
            agent_id=alias if alias is not None else 0,
            window_hours=None if hours is None else StatsWindowHours(hours),
            applied_window_hours=applied,
            cost=cost,
        )


type ActivityReader = Callable[[UUID, int | None, HostScopeCheck | None], AgentInspectStatistics]
