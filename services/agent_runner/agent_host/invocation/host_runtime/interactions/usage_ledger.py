from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.harness.jsonl import CallUsage
from base.api_contracts.web.statistics import (
    AgentCost,
    AgentInspectStatistics,
    StatsWindowHours,
)
from base.host.boundary.untyped import object_of
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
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


def earliest_activity_time(conn: Connection) -> datetime | None:
    candidates: list[datetime] = []
    match object_of(conn.execute("SELECT MIN(occurred_at) FROM host_llm_usage_ledger").fetchone):
        case (str() as raw,) if (parsed := parse_utc_iso(raw)) is not None:
            candidates.append(parsed)
        case _:
            pass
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


def price_meiva_call(
    call: CallUsage,
    *,
    inbox_id: int,
    prices: PriceBook,
    fallback_model: str | None,
) -> HostUsageRow:
    row = price_usage_row(
        call_id=call.call_id,
        turn_inbox_id=inbox_id,
        occurred_at=call.occurred_at,
        source="meiva",
        raw_model=call.model or fallback_model,
        calls=1,
        tokens_in=call.tokens_in,
        tokens_out=call.tokens_out,
        tokens_reasoning=call.tokens_reasoning,
        cache_read=call.cache_read,
        cache_write_5m=call.cache_write_5m,
        cache_write_1h=call.cache_write_1h,
        cache_write_30m=call.cache_write_30m,
        prices=prices,
        has_tokens=call.tokens_in > 0 or call.tokens_out > 0,
    )
    return row if call.cost_usd is None else replace(row, cost_usd=call.cost_usd, priced=True)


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
