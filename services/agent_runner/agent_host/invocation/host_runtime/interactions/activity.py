import asyncio
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.api_contracts.agent_contract import HARNESS_ADAPTER_FACTS, HarnessAdapterKind, is_built_in
from base.api_contracts.status import (
    HostTurnActivity,
    HostUsageRequest,
    HostUsageWindow,
    LiveHostUsage,
    SubscriptionBalance,
)
from base.api_contracts.web.attention import AttentionFocusIn
from base.api_contracts.web.statistics import AgentInspectStatistics, StatsTokens
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.db.sqlite.schemas.host import HOST_DB
from base.db.sqlite.write import WriteConnectionRejectedError, read_transaction, write_transaction
from base.host.boundary.untyped import object_of, object_sequence
from base.host.private_storage import open_private_file
from base.lm.pricing import PriceBook
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnRecord
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow

from ..config import HostConfig, ManagedBirthFacts
from ..host_db import (
    HostAttentionService,
    TurnActivityHourlyInput,
    UsageHourlyInput,
    ensure_host_db,
    format_utc_us,
    host_db_connection,
    hour_utc_str,
    parse_utc_iso,
    read_cluster_usage_summary,
    read_peer_running_count,
    read_peer_turn_activity,
    read_subscription_balances,
    seed_subscription_balances_from_dir,
    sync_local_usage_hours,
    upsert_local_turn_activity_hour,
    upsert_subscription_balance,
)
from .runtime_overrides import RuntimeHarnesses
from .usage_ledger import HostUsageLedgerService

_TIMEOUT_S = 0.25
_RETENTION = timedelta(days=30)
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS turn_activity (
        agent TEXT NOT NULL,
        operation TEXT NOT NULL,
        status TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        PRIMARY KEY (agent, operation, status)
    ) STRICT, WITHOUT ROWID
"""
_WINDOW = """
    SELECT COUNT(DISTINCT agent),
        COUNT(*) FILTER (WHERE status = 'running'),
        COUNT(*) FILTER (WHERE status = 'completed'),
        COUNT(*) FILTER (WHERE status = 'failed'),
        COUNT(*) FILTER (WHERE status = 'reconciliation_required')
    FROM turn_activity WHERE observed_at >= ? AND observed_at <= ?
"""


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds")


def _hour_turn_stats(
    turn_conn: Connection, *, hour_start: datetime
) -> tuple[tuple[str, ...], int, int, int, int]:
    start_s = _utc(hour_start)
    end_s = _utc(hour_start + timedelta(hours=1))
    row = object_of(
        turn_conn.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE status = 'running'),
                COUNT(*) FILTER (WHERE status = 'completed'),
                COUNT(*) FILTER (WHERE status = 'failed'),
                COUNT(*) FILTER (WHERE status = 'reconciliation_required')
            FROM turn_activity
            WHERE observed_at >= ? AND observed_at < ?
            """,
            (start_s, end_s),
        ).fetchone
    )
    agent_rows = object_sequence(
        turn_conn.execute(
            "SELECT DISTINCT agent FROM turn_activity WHERE observed_at >= ? AND observed_at < ?",
            (start_s, end_s),
        ).fetchall()
    )
    agents = tuple(r[0] for r in agent_rows if isinstance(r, tuple) and r and isinstance(r[0], str))
    match row:
        case (int() as started, int() as completed, int() as failed, int() as unknown):
            return agents, started, completed, failed, unknown
        case _:
            return agents, 0, 0, 0, 0


@dataclass(slots=True)
class LocalHostActivity:
    database: Path
    node: str
    darwin: bool
    clock: Callable[[], datetime]
    host_db: Path | None = None
    mint_span_id: Callable[[], str] | None = None
    system_timezone: str | tzinfo | None = None
    _available: bool = field(default=False, init=False)
    _attention: HostAttentionService = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._attention = HostAttentionService(
            self.database,
            self.host_db,
            self.node,
            self.darwin,
            self.clock,
            self.mint_span_id,
            default_timezone=self.system_timezone,
        )

    def initialize(self) -> None:
        try:
            self._initialize()
        except (OSError, SQLiteError, WriteConnectionRejectedError):
            logger.warning("Host activity index is unavailable")
        else:
            self._available = True

    def _initialize(self) -> None:
        os.close(open_private_file(str(self.database), os.O_RDWR | os.O_CREAT))
        now = self.clock()
        with write_transaction(self.database, darwin=self.darwin, timeout_s=_TIMEOUT_S) as conn:
            _ = conn.execute(_SCHEMA)
            _ = conn.execute(
                "CREATE INDEX IF NOT EXISTS turn_activity_window ON turn_activity (observed_at)"
            )
            _ = conn.execute("""
                CREATE TABLE IF NOT EXISTS turn_activity_coverage (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    since TEXT NOT NULL
                ) STRICT
            """)
            _ = conn.execute(
                "INSERT INTO turn_activity_coverage (singleton, since) VALUES (1, ?) "
                "ON CONFLICT (singleton) DO NOTHING",
                (_utc(now),),
            )
            _ = conn.execute(
                "DELETE FROM turn_activity WHERE observed_at < ?", (_utc(now - _RETENTION),)
            )
            self._attention.init_user_sends(conn, _utc(now - _RETENTION))
        if self.host_db is not None and self.host_db.is_file():
            self._seed_host_db(now)

    def _turn_activity_input(
        self, turn_conn: Connection, hour_start: datetime, updated_at: str
    ) -> TurnActivityHourlyInput:
        agents, started, completed, failed, unknown = _hour_turn_stats(
            turn_conn, hour_start=hour_start
        )
        return TurnActivityHourlyInput(
            host=self.node,
            hour_utc=hour_utc_str(hour_start),
            agent_ids=agents,
            started_count=started,
            completed_count=completed,
            failed_count=failed,
            reconciliation_required_count=unknown,
            updated_at=updated_at,
        )

    def _seed_host_db(self, now: datetime) -> None:
        if self.host_db is None:
            return
        try:
            with read_transaction(self.database, timeout_s=_TIMEOUT_S) as turn_conn:
                raw_ts = object_sequence(
                    turn_conn.execute("SELECT observed_at FROM turn_activity").fetchall()
                )
                hours = {
                    hour_utc_str(parsed)
                    for row in raw_ts
                    if isinstance(row, tuple)
                    and row
                    and isinstance(row[0], str)
                    and (parsed := parse_utc_iso(row[0])) is not None
                }
                if not hours:
                    return
                now_str = format_utc_us(now)
                items = [
                    self._turn_activity_input(turn_conn, h_dt, now_str)
                    for h_str in sorted(hours)
                    if (h_dt := parse_utc_iso(h_str)) is not None
                ]
            with host_db_connection(self.host_db, darwin=self.darwin) as host_conn:
                for item in items:
                    _ = upsert_local_turn_activity_hour(host_conn, item)
        except (OSError, SQLiteError, WriteConnectionRejectedError, ValueError):
            logger.warning("Unable to seed host_db turn activity from local index")

    def record(self, agent: UUID, turn: HostTurnRecord) -> None:
        if not self._available:
            return
        now = self.clock()
        try:
            with write_transaction(self.database, darwin=self.darwin, timeout_s=_TIMEOUT_S) as conn:
                _ = conn.execute(
                    "INSERT INTO turn_activity (agent, operation, status, observed_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (agent, operation, status) DO NOTHING",
                    (str(agent), turn.inbox_operation_id, turn.status.value, _utc(now)),
                )
        except (OSError, SQLiteError, WriteConnectionRejectedError):
            self._available = False
            logger.warning("Unable to record observed Host turn activity")
            return
        if self.host_db is not None and self.host_db.is_file():
            self._sync_hour_to_host_db(now)

    def _sync_hour_to_host_db(self, at: datetime) -> None:
        if self.host_db is None:
            return
        h_dt = parse_utc_iso(hour_utc_str(at))
        if h_dt is None:
            return
        try:
            with read_transaction(self.database, timeout_s=_TIMEOUT_S) as turn_conn:
                item = self._turn_activity_input(turn_conn, h_dt, format_utc_us(at))
            with host_db_connection(self.host_db, darwin=self.darwin) as host_conn:
                _ = upsert_local_turn_activity_hour(host_conn, item)
        except (OSError, SQLiteError, WriteConnectionRejectedError, ValueError):
            logger.warning("Unable to sync Host turn activity to host_db")

    def record_user_send(
        self, agent_id: int, at: datetime | None = None, *, operation_key: str | None = None
    ) -> None:
        if self._available:
            self._attention.record_user_send(agent_id, at, operation_key=operation_key)

    async def record_focus(self, request: AttentionFocusIn) -> tuple[int, bytes, str]:
        return await self._attention.record_focus(request)

    def _read_cluster_slice(
        self,
        now: datetime,
        duration: timedelta,
        local_agents: set[str],
        counts: tuple[int, int, int, int, int],
        running: int,
        since_dt: datetime,
    ) -> tuple[
        tuple[int, int, int, int, int],
        int,
        datetime,
        tuple[
            StatsTokens | None, float | None, float | None, float | None, float | None, float | None
        ],
    ]:
        if self.host_db is None or not self.host_db.is_file():
            return counts, running, since_dt, (None, None, None, None, None, None)
        cutoff_hour = hour_utc_str(now - duration)
        end_hour = hour_utc_str(now)
        with host_db_connection(self.host_db, read_only=True, timeout_s=_TIMEOUT_S) as host_conn:
            usage_summary = read_cluster_usage_summary(
                host_conn, local_host=self.node, cutoff_hour_utc=cutoff_hour, end_hour_utc=end_hour
            )
            peer_activity = read_peer_turn_activity(
                host_conn, local_host=self.node, cutoff_hour_utc=cutoff_hour, end_hour_utc=end_hour
            )
            total_running = running + read_peer_running_count(host_conn, local_host=self.node)
        agents, started, completed, failed, unknown = counts
        if (
            peer_activity.agent_ids
            or peer_activity.started
            or peer_activity.completed
            or peer_activity.failed
            or peer_activity.reconciliation_required
        ):
            if local_agents or peer_activity.agent_ids:
                agents = len(local_agents | peer_activity.agent_ids)
            started += peer_activity.started
            completed += peer_activity.completed
            failed += peer_activity.failed
            unknown += peer_activity.reconciliation_required
        for candidate in (usage_summary.earliest_hour_utc, peer_activity.earliest_hour_utc):
            if candidate is not None and candidate <= now:
                since_dt = min(since_dt, candidate)
        metrics: tuple[
            StatsTokens | None, float | None, float | None, float | None, float | None, float | None
        ] = (
            (
                usage_summary.tokens,
                usage_summary.cost_usd,
                usage_summary.subscription_cost_usd,
                usage_summary.openai_cost_usd,
                usage_summary.anthropic_cost_usd,
                usage_summary.google_cost_usd,
            )
            if usage_summary.has_usage_data
            else (None, None, None, None, None, None)
        )
        return (agents, started, completed, failed, unknown), total_running, since_dt, metrics

    def snapshot(self, hours: HostUsageWindow, running: int) -> LiveHostUsage:
        if not self._available:
            raise ValueError("Host activity index is unavailable")
        now = self.clock()
        duration = timedelta(minutes=5) if hours == 0 else timedelta(hours=hours)
        start_s, end_s = _utc(now - duration), _utc(now)
        with read_transaction(self.database, timeout_s=_TIMEOUT_S) as conn:
            since = object_of(conn.execute("SELECT since FROM turn_activity_coverage").fetchone)
            row = object_of(conn.execute(_WINDOW, (start_s, end_s)).fetchone)
            local_agent_rows = object_sequence(
                conn.execute(
                    "SELECT DISTINCT agent FROM turn_activity WHERE observed_at >= ? AND observed_at <= ?",
                    (start_s, end_s),
                ).fetchall()
            )
        match since:
            case (str() as recorded_since,):
                pass
            case _:
                raise ValueError("Host activity coverage is unavailable")
        match row:
            case (
                int() as agents,
                int() as started,
                int() as completed,
                int() as failed,
                int() as unknown,
            ):
                pass
            case _:
                raise ValueError("Host activity window is unavailable")

        local_agents = {
            r[0] for r in local_agent_rows if isinstance(r, tuple) and r and isinstance(r[0], str)
        }
        counts, total_running, since_dt, metrics = self._read_cluster_slice(
            now,
            duration,
            local_agents,
            (agents, started, completed, failed, unknown),
            running,
            datetime.fromisoformat(recorded_since),
        )
        agents, started, completed, failed, unknown = counts
        tokens, cost_usd, subscription_cost_usd, openai_cost, anthropic_cost, google_cost = metrics
        attention = self._attention.summarize(now, duration)
        activity = (
            HostTurnActivity(
                agents=agents,
                started=started,
                completed=completed,
                failed=failed,
                reconciliation_required=unknown,
            )
            if agents or started or completed or failed or unknown
            else None
        )
        return LiveHostUsage(
            node=self.node,
            as_of=now,
            window_hours=hours,
            activity=activity,
            running=total_running,
            recording_since=min(now, max(since_dt, now - _RETENTION)),
            tokens=tokens,
            cost_usd=cost_usd,
            subscription_cost_usd=subscription_cost_usd,
            openai_cost_usd=openai_cost,
            anthropic_cost_usd=anthropic_cost,
            google_cost_usd=google_cost,
            attention=attention,
        )

    async def read(self, request: HostUsageRequest, running: int) -> tuple[int, bytes, str]:
        try:
            snapshot = await asyncio.to_thread(self.snapshot, request.hours, running)
        except (OSError, SQLiteError, ValueError, WriteConnectionRejectedError):
            return 503, b'{"error":"Host usage is unavailable"}', "application/json"
        return 200, snapshot.model_dump_json().encode(), "application/json"


_USAGE_RETENTION = timedelta(days=30)
_BACKFILL_STEP_PAUSE_S = 0.05


def prepare_host_usage_db(
    home: Path,
    *,
    local_node: str,
    uid: int,
    now: datetime,
    darwin: bool,
) -> Path:
    host_db = ensure_host_db(home / "state")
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


def make_balance_persister(host_db: Path, *, darwin: bool) -> Callable[[SubscriptionBalance], None]:
    def persist(balance: SubscriptionBalance) -> None:
        try:
            with host_db_connection(host_db, darwin=darwin, timeout_s=_TIMEOUT_S) as conn:
                _ = upsert_subscription_balance(conn, balance)
        except (OSError, SQLiteError, WriteConnectionRejectedError, ValueError) as error:
            logger.warning(
                "Failed to persist subscription balance to host.db ({})", type(error).__name__
            )

    return persist


def make_balance_reader(
    host_db: Path, *, source_host: str | None = None
) -> Callable[[], tuple[SubscriptionBalance, ...]]:
    def read() -> tuple[SubscriptionBalance, ...]:
        if not host_db.is_file():
            return ()
        try:
            with HOST_DB.read(host_db, timeout_s=_TIMEOUT_S) as conn:
                return read_subscription_balances(conn, source_host=source_host)
        except (OSError, SQLiteError, WriteConnectionRejectedError):
            return ()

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
            return None
    occurred = parse_utc_iso(occurred_raw)
    if occurred is None or occurred < cutoff or occurred > upper:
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


@dataclass(slots=True)
class HostUsageSync:
    writes: HostLocalWrites
    host_db: Path
    local_node: str
    now: Callable[[], datetime]
    prices: PriceBook
    list_agents: Callable[[], tuple[UUID, ...]]
    darwin: bool = False

    def _accumulate_hours(
        self, target_hours: set[str] | None
    ) -> tuple[set[str], list[UsageHourlyInput]]:
        now_dt = self.now()
        cutoff = now_dt - _USAGE_RETENTION
        upper = now_dt + timedelta(minutes=5)
        cutoff_s = _utc(cutoff)
        buckets: dict[tuple[str, str, str], _HourlyUsageAccum] = {}
        for agent in self.list_agents():
            try:
                with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
                    has_ledger = object_of(
                        conn.execute(
                            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_llm_usage_ledger'"
                        ).fetchone
                    )
                    if has_ledger is None:
                        continue
                    rows = object_sequence(
                        conn.execute(
                            """
                            SELECT occurred_at, billing_mode, model, calls,
                                   tokens_in, tokens_out, cache_read,
                                   cache_write_5m, cache_write_1h, cache_write_30m,
                                   cost_usd, priced
                            FROM host_llm_usage_ledger
                            WHERE occurred_at >= ?
                            """,
                            (cutoff_s,),
                        ).fetchall()
                    )
            except (OSError, SQLiteError, WriteConnectionRejectedError):
                continue
            for row in rows:
                decoded = _decode_ledger_row(row, cutoff=cutoff, upper=upper, prices=self.prices)
                if decoded is not None and (target_hours is None or decoded[0][0] in target_hours):
                    _accumulate_usage_row(buckets, decoded)
        hours = set(target_hours) if target_hours is not None else {k[0] for k in buckets}
        updated_at = format_utc_us(now_dt)
        inputs = [
            UsageHourlyInput(
                host=self.local_node,
                hour_utc=hour,
                provider=provider,
                model=model,
                input_tokens=acc.input_tokens,
                output_tokens=acc.output_tokens,
                cache_read_tokens=acc.cache_read_tokens,
                cache_write_tokens=acc.cache_write_tokens,
                cache_metered_input_tokens=acc.cache_metered_input_tokens,
                cost_usd=round(acc.cost_usd, 6),
                subscription_cost_usd=round(acc.subscription_cost_usd, 6),
                request_count=acc.request_count,
                updated_at=updated_at,
            )
            for (hour, provider, model), acc in sorted(buckets.items())
        ]
        return hours, inputs

    def sync_hours(self, target_hours: set[str] | None = None) -> int:
        if not self.host_db.is_file():
            return 0
        hours, inputs = self._accumulate_hours(target_hours)
        if not hours:
            return 0
        updated_at = format_utc_us(self.now())
        try:
            with host_db_connection(self.host_db, darwin=self.darwin, timeout_s=_TIMEOUT_S) as conn:
                return sync_local_usage_hours(
                    conn,
                    host=self.local_node,
                    hours=sorted(hours),
                    rows=inputs,
                    updated_at=updated_at,
                )
        except (OSError, SQLiteError, WriteConnectionRejectedError) as error:
            logger.warning("Failed to sync usage hours to host.db ({})", type(error).__name__)
            return 0

    def on_rows_indexed(self, agent: UUID, rows: Sequence[HostUsageRow]) -> None:
        _ = agent
        hours = {hour_utc_str(row.occurred_at) for row in rows}
        if hours:
            _ = self.sync_hours(hours)


async def run_initial_usage_sync(
    sync: HostUsageSync,
    backfill_agent: Callable[[UUID], None],
) -> None:
    try:
        for agent in sync.list_agents():
            await asyncio.to_thread(backfill_agent, agent)
            await asyncio.sleep(_BACKFILL_STEP_PAUSE_S)
        _ = await asyncio.to_thread(sync.sync_hours, None)
    except (OSError, SQLiteError, WriteConnectionRejectedError, ValueError) as error:
        logger.warning("Initial host usage backfill failed ({})", type(error).__name__)


def build_usage_ledger(
    config: HostConfig,
    home: Path,
    writes: HostLocalWrites,
    harness: RuntimeHarnesses,
    aliases: LegacyAgentAliases | None,
    births: Mapping[UUID, ManagedBirthFacts],
    now: Callable[[], datetime],
    *,
    user_home: Path,
    on_rows_indexed: Callable[[UUID, Sequence[HostUsageRow]], None] | None = None,
) -> HostUsageLedgerService:
    config_by_agent = {entry.agent: entry for entry in config.agents}
    external = tuple(
        harness.value
        for harness, facts in HARNESS_ADAPTER_FACTS.items()
        if facts.kind is HarnessAdapterKind.EXTERNAL_CLI
    )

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
            if is_built_in(turn_harness):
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

    return HostUsageLedgerService(
        writes=writes,
        now=now,
        resolve_harness=resolve_usage_harness,
        lookup_alias=lookup_usage_alias,
        on_rows_indexed=on_rows_indexed,
    )


@dataclass(frozen=True, slots=True)
class HostBalanceHandles:
    host_db: Path
    persist_balance: Callable[[SubscriptionBalance], None]
    local_host_balances: Callable[[], tuple[SubscriptionBalance, ...]]
    cluster_balances: Callable[[], tuple[SubscriptionBalance, ...]]


@dataclass(frozen=True, slots=True)
class HostUsageServices:
    balances: HostBalanceHandles
    activity: LocalHostActivity
    usage_ledger: HostUsageLedgerService
    usage_sync: HostUsageSync
    births: dict[UUID, ManagedBirthFacts]
    aliases: LegacyAgentAliases | None = None

    def observe_turn(self, agent: UUID, record: HostTurnRecord) -> None:
        self.activity.record(agent, record)
        self.usage_ledger.record_turn(agent, record)

    def observe_delivery_turn(
        self,
        agent: UUID,
        record: HostTurnRecord,
        usage_rows: Sequence[HostUsageRow] = (),
    ) -> None:
        self.activity.record(agent, record)
        if usage_rows:
            self.usage_sync.on_rows_indexed(agent, usage_rows)

    def observe_user_send(self, agent: UUID, *, operation_key: str | None = None) -> None:
        alias: int | None = None
        if (birth := self.births.get(agent)) is not None:
            alias = birth.alias
        elif self.aliases is not None:
            alias = self.aliases.by_agent.get(agent)
        if alias is not None:
            self.activity.record_user_send(alias, operation_key=operation_key)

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
        persist_balance=make_balance_persister(host_db, darwin=darwin),
        local_host_balances=make_balance_reader(host_db, source_host=local_node),
        cluster_balances=make_balance_reader(host_db),
    )


def prepare_usage_services(
    balances: HostBalanceHandles,
    config: HostConfig,
    home: Path,
    writes: HostLocalWrites,
    harness: RuntimeHarnesses,
    aliases: LegacyAgentAliases | None,
    now: Callable[[], datetime],
    *,
    darwin: bool,
    user_home: Path,
    list_agents: Callable[[], tuple[UUID, ...]],
    mint_span_id: Callable[[], str] | None = None,
    system_timezone: str | tzinfo | None = None,
) -> HostUsageServices:
    births = {e.agent: facts for e in config.agents if (facts := e.managed_birth) is not None}
    activity = LocalHostActivity(
        home / "turn-activity.sqlite3",
        config.node,
        darwin,
        now,
        host_db=balances.host_db,
        mint_span_id=mint_span_id,
        system_timezone=system_timezone,
    )
    activity.initialize()
    usage_ledger = build_usage_ledger(
        config, home, writes, harness, aliases, births, now, user_home=user_home
    )
    usage_sync = HostUsageSync(
        writes=writes,
        host_db=balances.host_db,
        local_node=config.node,
        now=now,
        prices=usage_ledger.prices,
        list_agents=list_agents,
        darwin=darwin,
    )
    usage_ledger.on_rows_indexed = usage_sync.on_rows_indexed
    return HostUsageServices(
        balances=balances,
        activity=activity,
        usage_ledger=usage_ledger,
        usage_sync=usage_sync,
        births=births,
        aliases=aliases,
    )
