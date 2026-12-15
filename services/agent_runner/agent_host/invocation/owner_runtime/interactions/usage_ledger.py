from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage

from base.api_contracts.agent_contract import Harness
from base.api_contracts.web.statistics import AgentCost, StatsWindowHours
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.content import message_addl_kwargs
from base.lm.pricing import PriceBook, tally_tokens
from base.lm.pricing.archive import load_archive
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl
from base.lm.reasoning import extract_reasoning_tokens
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_native import read_native_turn_messages
from services.agent_runner.agent_host.invocation.owner_turn_store import (
    has_turn_schema,
    read_turn_timings,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerScopeCheck,
    OwnerTurnFailure,
    OwnerTurnRecord,
    OwnerTurnResult,
    OwnerTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import (
    OwnerUsageRow,
    extract_provider_turn_usage,
    price_usage_row,
)

from ..config import ManagedBirthFacts, NodeConfig
from .operator_contracts import JSONAnswer, OperatorActivityQuery, operator_json
from .runtime_overrides import RuntimeHarnesses

_log = logging.getLogger(__name__)
_BACKFILL_BATCH_LIMIT = 256

_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_llm_usage_ledger (
    call_id TEXT PRIMARY KEY,
    turn_inbox_id INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    billing_mode TEXT NOT NULL CHECK (billing_mode IN ('subscription', 'api')),
    model TEXT NOT NULL,
    calls INTEGER NOT NULL CHECK (calls >= 1),
    tokens_in INTEGER NOT NULL CHECK (tokens_in >= 0),
    tokens_out INTEGER NOT NULL CHECK (tokens_out >= 0),
    tokens_reasoning INTEGER NOT NULL CHECK (tokens_reasoning >= 0),
    cache_read INTEGER,
    cache_write_5m INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_5m >= 0),
    cache_write_1h INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_1h >= 0),
    cache_write_30m INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_30m >= 0),
    cost_usd REAL,
    priced INTEGER NOT NULL CHECK (priced IN (0, 1))
) STRICT
"""
_LEDGER_INDEX = """
CREATE INDEX IF NOT EXISTS idx_owner_llm_usage_ledger_occurred_at
    ON owner_llm_usage_ledger (occurred_at)
"""
_INDEXED_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_llm_usage_indexed_turns (
    inbox_id INTEGER PRIMARY KEY
) STRICT
"""
_UPSERT_SQL = """
INSERT INTO owner_llm_usage_ledger (
    call_id, turn_inbox_id, occurred_at, billing_mode, model, calls,
    tokens_in, tokens_out, tokens_reasoning, cache_read,
    cache_write_5m, cache_write_1h, cache_write_30m, cost_usd, priced
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (call_id) DO NOTHING
"""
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
FROM owner_llm_usage_ledger
"""


def _table_exists(conn: Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def ensure_usage_schema(conn: Connection) -> None:
    _ = conn.execute(_LEDGER_SCHEMA)
    _ = conn.execute(_LEDGER_INDEX)
    _ = conn.execute(_INDEXED_SCHEMA)


def _iso_utc(dt: datetime) -> str:
    utc = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc.isoformat(timespec="microseconds")


def upsert_usage_rows(conn: Connection, rows: Sequence[OwnerUsageRow]) -> int:
    ensure_usage_schema(conn)
    inserted = 0
    for row in rows:
        cursor = conn.execute(
            _UPSERT_SQL,
            (
                row.call_id,
                row.turn_inbox_id,
                _iso_utc(row.occurred_at),
                row.billing_mode,
                row.model,
                row.calls,
                row.tokens_in,
                row.tokens_out,
                row.tokens_reasoning,
                row.cache_read,
                row.cache_write_5m,
                row.cache_write_1h,
                row.cache_write_30m,
                row.cost_usd,
                1 if row.priced else 0,
            ),
        )
        if cursor.rowcount == 1:
            inserted += 1
    return inserted


def mark_turns_indexed(conn: Connection, inbox_ids: Sequence[int]) -> None:
    if not inbox_ids:
        return
    ensure_usage_schema(conn)
    _ = conn.executemany(
        "INSERT INTO owner_llm_usage_indexed_turns (inbox_id) VALUES (?) "
        "ON CONFLICT (inbox_id) DO NOTHING",
        [(inbox_id,) for inbox_id in inbox_ids],
    )


def unindexed_settled_turns(
    conn: Connection, *, limit: int = _BACKFILL_BATCH_LIMIT
) -> tuple[tuple[OwnerTurnRecord, str | None], ...]:
    if not has_turn_schema(conn):
        return ()
    has_indexed = _table_exists(conn, "owner_llm_usage_indexed_turns")
    where = (
        "WHERE status IN ('completed', 'failed') "
        "AND inbox_id NOT IN (SELECT inbox_id FROM owner_llm_usage_indexed_turns)"
        if has_indexed
        else "WHERE status IN ('completed', 'failed')"
    )
    raw_rows = object_sequence(
        conn.execute(
            f"""
            SELECT inbox_id, inbox_operation_id, receipt_digest, generation, status,
                   result_json, publication_id, failure_reason
            FROM owner_turns
            {where}
            ORDER BY inbox_id ASC
            LIMIT ?
            """,  # noqa: S608
            (limit,),
        ).fetchall()
    )
    records = [_decode_turn(row) for row in raw_rows]
    if not records:
        return ()
    timings = read_turn_timings(conn, [record.inbox_id for record in records])
    out: list[tuple[OwnerTurnRecord, str | None]] = []
    for record in records:
        timing = timings.get(record.inbox_id)
        ts = (timing[1] or timing[0]) if timing is not None else None
        out.append((record, ts))
    return tuple(out)


def _decode_turn(row: object) -> OwnerTurnRecord:
    match row:
        case (
            int() as inbox_id,
            str() as operation_id,
            str() as digest,
            int() as generation,
            str() as raw_status,
            (str() | None) as result_json,
            (int() | None) as publication_id,
            (str() | None) as raw_failure,
        ):
            result = (
                None if result_json is None else OwnerTurnResult.model_validate_json(result_json)
            )
            return OwnerTurnRecord(
                inbox_id,
                operation_id,
                digest,
                generation,
                OwnerTurnStatus(raw_status),
                result,
                publication_id,
                None if raw_failure is None else OwnerTurnFailure(raw_failure),
            )
        case _:
            raise ValueError("malformed owner turn journal row")


def earliest_activity_time(conn: Connection) -> datetime | None:
    candidates: list[datetime] = []
    if _table_exists(conn, "owner_llm_usage_ledger"):
        match object_of(
            conn.execute("SELECT MIN(occurred_at) FROM owner_llm_usage_ledger").fetchone
        ):
            case (str() as raw,) if (parsed := _parse_iso(raw)) is not None:
                candidates.append(parsed)
            case _:
                pass
    if _table_exists(conn, "owner_turn_timing"):
        match object_of(conn.execute("SELECT MIN(started_at) FROM owner_turn_timing").fetchone):
            case (str() as raw,) if (parsed := _parse_iso(raw)) is not None:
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
    if not _table_exists(conn, "owner_llm_usage_ledger"):
        return _empty_cost(), applied

    if hours is None:
        raw = object_of(conn.execute(_ROLLUP_SELECT).fetchone)
    elif hours == StatsWindowHours.M5:
        cutoff = _iso_utc(now_utc - timedelta(minutes=5))
        raw = object_of(
            conn.execute(f"{_ROLLUP_SELECT} WHERE occurred_at >= ?", (cutoff,)).fetchone
        )
    else:
        cutoff = _iso_utc(now_utc - timedelta(hours=hours))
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


def extract_native_turn_usage(
    conn: Connection,
    turn: OwnerTurnRecord,
    *,
    prices: PriceBook,
    fallback_model: str | None,
    fallback_time: datetime,
) -> tuple[OwnerUsageRow, ...]:
    result = turn.result
    if result is None or result.harness != "meiva":
        return ()
    messages = read_native_turn_messages(conn, result)
    if not messages:
        return ()
    turn_messages = _slice_native_turn_messages(messages, turn.inbox_id)
    rows: list[OwnerUsageRow] = []
    for seq, msg in enumerate(turn_messages):
        if not isinstance(msg, AIMessage):
            continue
        row = _native_ai_usage_row(
            msg,
            session_id=result.session_id,
            inbox_id=turn.inbox_id,
            seq=seq,
            fallback_model=fallback_model,
            fallback_time=fallback_time,
            prices=prices,
        )
        if row is not None:
            rows.append(row)
    return tuple(rows)


def _slice_native_turn_messages(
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


def _extract_native_tokens(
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


def _native_ai_usage_row(
    msg: AIMessage,
    *,
    session_id: str,
    inbox_id: int,
    seq: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> OwnerUsageRow | None:
    addl = message_addl_kwargs(msg)
    stamped = addl.get("meiva_usage")
    if is_object_dict(stamped):
        return _from_stamped_native(
            stamped,
            msg=msg,
            session_id=session_id,
            inbox_id=inbox_id,
            seq=seq,
            fallback_model=fallback_model,
            fallback_time=fallback_time,
            prices=prices,
        )
    extracted = _extract_native_tokens(msg)
    if extracted is None:
        return None
    in_total, out_total, metered_cache, details_map = extracted
    raw_model = _response_model(msg) or fallback_model
    ttl = default_write_ttl(prices.vendor(raw_model) if raw_model else None)
    w5m, w1h, w30m = cache_write_tokens(details_map, default_ttl=ttl)
    reasoning = extract_reasoning_tokens(msg.usage_metadata, content=msg.content)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    call_id = _native_call_id(msg, session_id=session_id, inbox_id=inbox_id, seq=seq)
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


def _from_stamped_native(
    stamped: dict[str, object],
    *,
    msg: AIMessage,
    session_id: str,
    inbox_id: int,
    seq: int,
    fallback_model: str | None,
    fallback_time: datetime,
    prices: PriceBook,
) -> OwnerUsageRow:
    raw_call_id = stamped.get("call_id")
    call_id = (
        raw_call_id
        if isinstance(raw_call_id, str) and raw_call_id
        else _native_call_id(msg, session_id=session_id, inbox_id=inbox_id, seq=seq)
    )
    raw_ts = stamped.get("occurred_at")
    occurred_at = (_parse_iso(raw_ts) if isinstance(raw_ts, str) else None) or fallback_time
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
        return OwnerUsageRow(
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


def _native_call_id(msg: AIMessage, *, session_id: str, inbox_id: int, seq: int) -> str:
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


def _parse_iso(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def default_price_book() -> PriceBook:
    return PriceBook(load_archive(), {})


@dataclass(slots=True)
class OwnerUsageLedgerService:
    writes: OwnerLocalWrites
    now: Callable[[], datetime]
    resolve_harness: Callable[[UUID, str], tuple[Path, Path, str | None] | None]
    lookup_alias: Callable[[UUID], int | None] | None = None
    lookup_spawned_at: Callable[[UUID], datetime | None] | None = None
    prices: PriceBook = field(default_factory=default_price_book)

    def record_turn(self, agent: UUID, record: OwnerTurnRecord) -> None:
        if record.status not in (OwnerTurnStatus.COMPLETED, OwnerTurnStatus.FAILED):
            return
        try:
            self._index_turns(agent, ((record, None),))
        except Exception:
            _log.warning(
                "Failed to record LLM usage for agent %s turn %s",
                agent,
                record.inbox_id,
                exc_info=True,
            )

    def query_activity(
        self,
        agent: UUID,
        *,
        hours: int | None,
        authorize: OwnerScopeCheck | None = None,
    ) -> dict[str, object]:
        self._lazy_backfill(agent, authorize=authorize)
        now = self.now()
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            _,
        ):
            spawned = self.lookup_spawned_at(agent) if self.lookup_spawned_at is not None else None
            created_at = spawned or earliest_activity_time(conn)
            cost, applied = query_usage_window(conn, now=now, hours=hours, created_at=created_at)
        alias = self.lookup_alias(agent) if self.lookup_alias is not None else None
        return {
            "agent": str(agent),
            "agent_id": alias if alias is not None else 0,
            "window_hours": hours,
            "applied_window_hours": applied,
            "cost": json.loads(cost.model_dump_json()),
        }

    def _lazy_backfill(self, agent: UUID, *, authorize: OwnerScopeCheck | None) -> None:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            if not state.writable:
                return
            pending = unindexed_settled_turns(conn, limit=_BACKFILL_BATCH_LIMIT)
        if not pending:
            return
        self._index_turns(agent, pending, authorize=authorize)

    def _index_turns(
        self,
        agent: UUID,
        turns: Sequence[tuple[OwnerTurnRecord, str | None]],
        *,
        authorize: OwnerScopeCheck | None = None,
    ) -> None:
        extracted: list[OwnerUsageRow] = []
        indexed_ids: list[int] = []
        native_turns: list[tuple[OwnerTurnRecord, datetime]] = []
        fallback_now = self.now()

        for record, raw_ts in turns:
            indexed_ids.append(record.inbox_id)
            result = record.result
            if result is None:
                continue
            fallback_time = (_parse_iso(raw_ts) if raw_ts is not None else None) or fallback_now
            if result.harness == "meiva":
                native_turns.append((record, fallback_time))
                continue
            resolved = self.resolve_harness(agent, result.harness)
            if resolved is None:
                continue
            provider_home, workspace, fallback_model = resolved
            try:
                rows = extract_provider_turn_usage(
                    home=provider_home,
                    workspace=workspace,
                    result=result,
                    inbox_id=record.inbox_id,
                    fallback_model=fallback_model,
                    fallback_time=fallback_time,
                    prices=self.prices,
                )
            except (OSError, RuntimeError, ValueError) as error:
                _log.debug(
                    "Skipping unavailable provider usage for agent %s turn %s (%s)",
                    agent,
                    record.inbox_id,
                    type(error).__name__,
                )
                continue
            extracted.extend(rows)

        if native_turns:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                for record, fallback_time in native_turns:
                    resolved = self.resolve_harness(agent, "meiva")
                    fallback_model = resolved[2] if resolved is not None else None
                    try:
                        extracted.extend(
                            extract_native_turn_usage(
                                conn,
                                record,
                                prices=self.prices,
                                fallback_model=fallback_model,
                                fallback_time=fallback_time,
                            )
                        )
                    except (SQLiteError, ValueError) as error:
                        _log.debug(
                            "Skipping unavailable native usage for agent %s turn %s (%s)",
                            agent,
                            record.inbox_id,
                            type(error).__name__,
                        )

        with self.writes.local_turn_transaction(agent, write=True, authorize=authorize) as (
            conn,
            state,
        ):
            if not state.writable:
                return
            if extracted:
                _ = upsert_usage_rows(conn, extracted)
            mark_turns_indexed(conn, indexed_ids)


def build_usage_ledger(
    config: NodeConfig,
    home: Path,
    writes: OwnerLocalWrites,
    harness: RuntimeHarnesses,
    aliases: LegacyAgentAliases | None,
    births: Mapping[UUID, ManagedBirthFacts],
    now: Callable[[], datetime],
    *,
    user_home: Path,
) -> OwnerUsageLedgerService:
    config_by_agent = {entry.agent: entry for entry in config.agents}
    external = (Harness.CLAUDE_CODE.value, Harness.CODEX.value, Harness.ANTIGRAVITY.value)

    def resolve_usage_harness(
        agent: UUID, turn_harness: str
    ) -> tuple[Path, Path, str | None] | None:
        settings = harness.settings.get(agent)
        if settings is not None:
            provider_home = settings.record_provider_home(turn_harness)
            if provider_home is None and turn_harness in external:
                provider_home = config.default_external_provider_home(turn_harness, user_home)
            if provider_home is not None:
                return provider_home, settings.workspace, settings.model
        entry = config_by_agent.get(agent)
        if entry is not None:
            if turn_harness == Harness.MEIVA.value:
                return home, entry.workspace, entry.model
            if turn_harness in external:
                return (
                    config.default_external_provider_home(turn_harness, user_home),
                    entry.workspace,
                    entry.model,
                )
        return None

    def lookup_usage_alias(agent: UUID) -> int | None:
        if (birth := births.get(agent)) is not None:
            return birth.alias
        return None if aliases is None else aliases.by_agent.get(agent)

    return OwnerUsageLedgerService(
        writes=writes,
        now=now,
        resolve_harness=resolve_usage_harness,
        lookup_alias=lookup_usage_alias,
    )


type ActivityReader = Callable[[UUID, int | None, OwnerScopeCheck | None], dict[str, object]]


async def dispatch_activity_query(
    usage_activity: ActivityReader | None,
    require_agent: Callable[[UUID], UUID],
    raw: bytes,
    *,
    expected_agent: UUID | None = None,
    authorize: OwnerScopeCheck | None = None,
) -> JSONAnswer:
    query = OperatorActivityQuery.model_validate_json(raw)
    if expected_agent is not None and query.agent != expected_agent:
        raise ValueError("operator activity targets a different Agent")
    agent = require_agent(query.agent)
    if usage_activity is None:
        return operator_json(404, {"error": "agent activity usage is unavailable"})
    hours = None if query.hours is None else int(query.hours)
    return operator_json(200, await asyncio.to_thread(usage_activity, agent, hours, authorize))
