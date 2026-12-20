import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import TypedDict
from uuid import UUID

from base.api_contracts.host.status import (
    HostAttentionSummary,
    HostTurnActivity,
    HostUsageRequest,
    LiveHostUsage,
    SubscriptionBalance,
)
from base.api_contracts.web.statistics import AgentInspectStatistics, StatsTokens
from base.db.sqlite.write import WriteConnectionRejectedError
from base.host.boundary.untyped import object_sequence
from base.lm.pricing import PriceBook
from base.log import logger
from meiva_meta_harness.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import iso_utc
from meiva_meta_harness.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.domain.inbox.attention.model import UserSend
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.storage.schemas.host import HOST_DB

from ..config import HostConfig, ManagedBirthFacts
from ..host_db import (
    HostAttentionService,
    ensure_host_db,
    host_db_connection,
    hour_utc_str,
    parse_utc_iso,
    read_subscription_balances,
    seed_subscription_balances_from_dir,
    summarize_host_attention,
    upsert_subscription_balance,
)
from .activity_peer import (
    ActivityRequest,
    ActivitySnapshot,
    TurnHour,
    UsageHour,
    activity_duration,
    pull_activity,
    read_local_activity,
)
from .activity_turns import TurnActivity, accumulate_turn_activity
from .usage_ledger import HostUsageLedgerService, earliest_activity_time

_TIMEOUT_S = 0.25
_RETENTION = timedelta(days=30)


def prepare_host_usage_db(
    home: Path,
    *,
    local_node: str,
    uid: int,
    now: datetime,
    darwin: bool,
) -> Path:
    host_db = ensure_host_db(home / "state", darwin=darwin)
    try:
        with host_db_connection(host_db, darwin=darwin, timeout_s=_TIMEOUT_S) as conn:
            seeded = seed_subscription_balances_from_dir(
                conn,
                home / "subscription-balances",
                local_node=local_node,
                uid=uid,
                now=now,
            )
            if seeded:
                logger.info("Seeded {} subscription balances into host.db", seeded)
    except (OSError, SQLiteError, WriteConnectionRejectedError) as error:
        logger.warning("Host subscription balance seeding failed ({})", type(error).__name__)
    return host_db


def make_balance_persister(
    host_db: Path, *, local_node: str, darwin: bool
) -> Callable[[SubscriptionBalance], None]:
    def persist(balance: SubscriptionBalance) -> None:
        try:
            with host_db_connection(host_db, darwin=darwin, timeout_s=_TIMEOUT_S) as conn:
                _ = upsert_subscription_balance(conn, balance, local_host=local_node)
        except (OSError, SQLiteError, WriteConnectionRejectedError, ValueError) as error:
            logger.warning(
                "Failed to persist subscription balance to host.db ({})", type(error).__name__
            )

    return persist


def make_balance_reader(
    host_db: Path, *, source_host: str
) -> Callable[[], tuple[SubscriptionBalance, ...]]:
    def read() -> tuple[SubscriptionBalance, ...]:
        with HOST_DB.read(host_db, timeout_s=_TIMEOUT_S) as conn:
            return read_subscription_balances(conn, source_host=source_host)

    return read


@dataclass(slots=True)
class _HourlyUsageAccum:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cache_metered_input_tokens: int = 0
    cost_usd: float = 0.0
    subscription_cost_usd: float = 0.0
    request_count: int = 0


def _decode_ledger_row(
    row: object,
    *,
    cutoff: datetime,
    upper: datetime,
    prices: PriceBook,
) -> tuple[tuple[str, str, str], int, int, int, int, int, float, float, int] | None:
    match row:
        case (
            str() as occurred_raw,
            str() as billing_mode,
            str() as model,
            int() as calls,
            int() as tokens_in,
            int() as tokens_out,
            (int() | None) as cache_read,
            int() as cw5,
            int() as cw1,
            int() as cw30,
            (int() | float() | None) as cost_usd,
            int() as priced,
        ):
            pass
        case _:
            raise ValueError("Invalid usage ledger row")
    occurred = parse_utc_iso(occurred_raw)
    if occurred is None:
        raise ValueError("Invalid usage ledger timestamp")
    if occurred < cutoff or occurred >= upper:
        return None
    provider = prices.vendor(model) or "unknown"
    read_val = 0 if cache_read is None else cache_read
    metered_in = tokens_in if cache_read is not None else 0
    write_val = cw5 + cw1 + cw30
    price_val = float(cost_usd) if (priced == 1 and cost_usd is not None) else 0.0
    api_val = price_val if billing_mode == "api" else 0.0
    sub_val = price_val if billing_mode == "subscription" else 0.0
    return (
        (hour_utc_str(occurred), provider, model),
        tokens_in,
        tokens_out,
        read_val,
        write_val,
        metered_in,
        api_val,
        sub_val,
        calls,
    )


def _accumulate_usage_row(
    buckets: dict[tuple[str, str, str], _HourlyUsageAccum],
    decoded: tuple[tuple[str, str, str], int, int, int, int, int, float, float, int],
) -> None:
    key, tokens_in, tokens_out, read_val, write_val, metered_in, api_val, sub_val, calls = decoded
    acc = buckets.get(key)
    if acc is None:
        acc = _HourlyUsageAccum()
        buckets[key] = acc
    acc.input_tokens += tokens_in
    acc.output_tokens += tokens_out
    acc.cache_read_tokens += read_val
    acc.cache_write_tokens += write_val
    acc.cache_metered_input_tokens += metered_in
    acc.cost_usd += api_val
    acc.subscription_cost_usd += sub_val
    acc.request_count += calls


def _read_usage(
    conn: Connection,
    start: datetime,
    end: datetime,
    prices: PriceBook,
    buckets: dict[tuple[str, str, str], _HourlyUsageAccum],
) -> None:
    cursor = conn.execute(
        """
        SELECT occurred_at, billing_mode, model, calls, tokens_in, tokens_out, cache_read,
               cache_write_5m, cache_write_1h, cache_write_30m, cost_usd, priced
        FROM host_llm_usage_ledger WHERE occurred_at >= ? AND occurred_at < ?
        """,
        (iso_utc(start), iso_utc(end)),
    )
    for row in object_sequence(cursor.fetchall()):
        decoded = _decode_ledger_row(row, cutoff=start, upper=end, prices=prices)
        if decoded is not None:
            _accumulate_usage_row(buckets, decoded)


@dataclass(frozen=True, slots=True)
class LocalHostActivity:
    node: str
    clock: Callable[[], datetime]
    writes: HostLocalWrites
    agents: Callable[[], tuple[UUID, ...]]
    prices: PriceBook
    attention: HostAttentionService

    def snapshot(self, request: ActivityRequest, running: int) -> ActivitySnapshot:
        now = request.as_of
        start = now - activity_duration(request.hours)
        recording_since = now
        usage: dict[tuple[str, str, str], _HourlyUsageAccum] = {}
        turns: dict[datetime, TurnActivity] = {}
        for agent in self.agents():
            try:
                with self.writes.local_turn_transaction(agent, write=False) as (conn, authority):
                    if authority.host_node != self.node:
                        continue
                    if (first := earliest_activity_time(conn)) is not None:
                        recording_since = min(recording_since, first)
                    _read_usage(conn, start, now, self.prices, usage)
                    accumulate_turn_activity(conn, agent, start, now, turns)
            except NotCurrentHostError:
                continue
        spans, sends = self.attention.read(start, now)
        return ActivitySnapshot(
            node=self.node,
            as_of=now,
            hours=request.hours,
            running=running,
            recording_since=max(recording_since, now - _RETENTION),
            usage_hourly=tuple(
                UsageHour(
                    hour_utc=datetime.fromisoformat(hour),
                    provider=provider,
                    model=model,
                    input_tokens=acc.input_tokens,
                    output_tokens=acc.output_tokens,
                    cache_read_tokens=acc.cache_read_tokens,
                    cache_write_tokens=acc.cache_write_tokens,
                    cache_metered_input_tokens=acc.cache_metered_input_tokens,
                    cost_usd=acc.cost_usd,
                    subscription_cost_usd=acc.subscription_cost_usd,
                    request_count=acc.request_count,
                )
                for (hour, provider, model), acc in sorted(usage.items())
            ),
            turn_activity_hourly=tuple(
                TurnHour(
                    hour_utc=hour,
                    agents=tuple(sorted(acc.agents)),
                    started=acc.started,
                    completed=acc.completed,
                    failed=acc.failed,
                    reconciliation_required=acc.reconciliation_required,
                )
                for hour, acc in sorted(turns.items())
            ),
            attention_spans=spans,
            user_sends=sends,
        )

    async def read(
        self,
        request: HostUsageRequest,
        running: Callable[[], int],
        exchange: AgentMessagePeerExchange | None,
        nodes: frozenset[str],
    ) -> tuple[int, bytes, str]:
        query = ActivityRequest(
            ingress=self.node, as_of=self.clock().astimezone(UTC), hours=request.hours
        )
        try:
            local, peers = await asyncio.gather(
                read_local_activity(partial(self.snapshot, running=running()), query),
                pull_activity(exchange, nodes - {self.node}, query),
            )
            snapshot = merge_activity(
                local,
                tuple(peers.replies.values()),
                peers.unavailable_hosts,
                self.attention.default_timezone,
            )
        except (OSError, SQLiteError, ValueError, WriteConnectionRejectedError):
            return 503, b'{"error":"Host usage is unavailable"}', "application/json"
        return 200, snapshot.model_dump_json().encode(), "application/json"


def _turn_totals(sources: tuple[ActivitySnapshot, ...]) -> HostTurnActivity | None:
    turns = tuple(row for source in sources for row in source.turn_activity_hourly)
    if not turns:
        return None
    return HostTurnActivity(
        agents=len({agent for row in turns for agent in row.agents}),
        started=sum(row.started for row in turns),
        completed=sum(row.completed for row in turns),
        failed=sum(row.failed for row in turns),
        reconciliation_required=sum(row.reconciliation_required for row in turns),
    )


class _UsageTotals(TypedDict, total=False):
    tokens: StatsTokens
    cost_usd: float
    subscription_cost_usd: float
    openai_cost_usd: float
    anthropic_cost_usd: float
    google_cost_usd: float


def _usage_totals(sources: tuple[ActivitySnapshot, ...]) -> _UsageTotals:
    usage = tuple(row for source in sources for row in source.usage_hourly)
    if not usage:
        return {}
    metered = sum(row.cache_metered_input_tokens for row in usage)
    cache_read = sum(row.cache_read_tokens for row in usage)
    cost = {
        provider: round(sum(row.cost_usd for row in usage if row.provider == provider), 6)
        for provider in ("openai", "anthropic", "google")
    }
    return _UsageTotals(
        tokens=StatsTokens(
            input=sum(row.input_tokens for row in usage),
            output=sum(row.output_tokens for row in usage),
            cache_read=cache_read,
            cache_hit_pct=round(min(100.0, 100 * cache_read / metered), 2) if metered else None,
        ),
        cost_usd=round(sum(row.cost_usd for row in usage), 6),
        subscription_cost_usd=round(sum(row.subscription_cost_usd for row in usage), 6),
        openai_cost_usd=cost["openai"],
        anthropic_cost_usd=cost["anthropic"],
        google_cost_usd=cost["google"],
    )


def _attention_totals(
    sources: tuple[ActivitySnapshot, ...],
    since: datetime,
    until: datetime,
    zone: str | tzinfo | None,
) -> HostAttentionSummary:
    spans = {
        (source.node, span.span_id): span for source in sources for span in source.attention_spans
    }
    sends = {(source.node, send.id): send for source in sources for send in source.user_sends}
    return summarize_host_attention(
        tuple(event for key in sorted(spans) for event in spans[key].events()),
        tuple(UserSend(at=sends[key].at, agent_id=sends[key].agent_id) for key in sorted(sends)),
        since=since,
        until=until,
        default_timezone=zone,
    )


def merge_activity(
    local: ActivitySnapshot,
    peers: tuple[ActivitySnapshot, ...],
    unavailable_hosts: tuple[str, ...],
    timezone: str | tzinfo | None,
) -> LiveHostUsage:
    sources = (local, *peers)
    return LiveHostUsage(
        node=local.node,
        as_of=local.as_of,
        window_hours=local.hours,
        unavailable_hosts=unavailable_hosts,
        activity=_turn_totals(sources),
        running=sum(source.running for source in sources),
        recording_since=min(source.recording_since for source in sources),
        attention=_attention_totals(
            sources,
            local.as_of - activity_duration(local.hours),
            local.as_of,
            timezone,
        ),
        **_usage_totals(sources),
    )


def build_usage_ledger(
    writes: HostLocalWrites,
    aliases: LegacyAgentAliases | None,
    births: Mapping[UUID, ManagedBirthFacts],
    now: Callable[[], datetime],
) -> HostUsageLedgerService:
    def lookup_usage_alias(agent: UUID) -> int | None:
        if (birth := births.get(agent)) is not None:
            return birth.alias
        return None if aliases is None else aliases.by_agent.get(agent)

    return HostUsageLedgerService(
        writes=writes,
        now=now,
        lookup_alias=lookup_usage_alias,
    )


@dataclass(frozen=True, slots=True)
class HostBalanceHandles:
    host_db: Path
    persist_balance: Callable[[SubscriptionBalance], None]
    local_host_balances: Callable[[], tuple[SubscriptionBalance, ...]]


@dataclass(frozen=True, slots=True)
class HostUsageServices:
    balances: HostBalanceHandles
    activity: LocalHostActivity
    usage_ledger: HostUsageLedgerService
    births: dict[UUID, ManagedBirthFacts]
    aliases: LegacyAgentAliases | None = None

    def observe_user_send(self, agent: UUID) -> None:
        alias: int | None = None
        if (birth := self.births.get(agent)) is not None:
            alias = birth.alias
        elif self.aliases is not None:
            alias = self.aliases.by_agent.get(agent)
        if alias is not None:
            self.activity.attention.record_user_send(alias)

    def query_activity(
        self, agent: UUID, hours: int | None, authorize: HostScopeCheck | None = None
    ) -> AgentInspectStatistics:
        return self.usage_ledger.query_activity(agent, hours=hours, authorize=authorize)


def prepare_host_balances(
    home: Path, local_node: str, uid: int, now: datetime, *, darwin: bool
) -> HostBalanceHandles:
    host_db = prepare_host_usage_db(home, local_node=local_node, uid=uid, now=now, darwin=darwin)
    return HostBalanceHandles(
        host_db=host_db,
        persist_balance=make_balance_persister(host_db, local_node=local_node, darwin=darwin),
        local_host_balances=make_balance_reader(host_db, source_host=local_node),
    )


def prepare_usage_services(
    balances: HostBalanceHandles,
    config: HostConfig,
    home: Path,
    writes: HostLocalWrites,
    aliases: LegacyAgentAliases | None,
    now: Callable[[], datetime],
    *,
    darwin: bool,
    list_agents: Callable[[], tuple[UUID, ...]],
    mint_span_id: Callable[[], str] | None = None,
    system_timezone: str | tzinfo | None = None,
) -> HostUsageServices:
    births = {e.agent: facts for e in config.agents if (facts := e.managed_birth) is not None}
    attention = HostAttentionService(
        home / "turn-activity.sqlite3",
        balances.host_db,
        config.node,
        darwin,
        now,
        mint_span_id=mint_span_id,
        default_timezone=system_timezone,
    )
    attention.initialize(now() - _RETENTION)
    usage_ledger = build_usage_ledger(writes, aliases, births, now)
    return HostUsageServices(
        balances=balances,
        activity=LocalHostActivity(
            config.node, now, writes, list_agents, usage_ledger.prices, attention
        ),
        usage_ledger=usage_ledger,
        births=births,
        aliases=aliases,
    )
