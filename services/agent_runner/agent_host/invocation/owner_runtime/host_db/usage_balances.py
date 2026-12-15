from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypeGuard

from pydantic import TypeAdapter, ValidationError

from base.api_contracts.status import SubscriptionBalance, SubscriptionProvider, SubscriptionWindow
from base.api_contracts.web.statistics import StatsTokens
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of, object_sequence

from .outbox import append_sync_event, is_newer_or_equal_ts

_log = logging.getLogger(__name__)
_MAX_RECEIPT_BYTES = 4096
_DEFAULT_FALLBACK_TTL = timedelta(minutes=30)
_WINDOWS_ADAPTER: TypeAdapter[tuple[SubscriptionWindow, ...]] = TypeAdapter(
    tuple[SubscriptionWindow, ...]
)


def format_utc_us(at: datetime) -> str:
    utc = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return utc.isoformat(timespec="microseconds").replace("+00:00", "Z")


def hour_utc_str(at: datetime) -> str:
    utc = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return utc.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00:00Z")


def parse_utc_iso(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _is_row_tuple(value: object) -> TypeGuard[tuple[object, ...]]:
    return isinstance(value, tuple)


def _row_tuple(row: object) -> tuple[object, ...]:
    if not _is_row_tuple(row):
        raise TypeError("expected SQLite row tuple")
    return row


def _cell_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected integer SQLite cell, got {type(value).__name__}")
    return value


def _cell_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"expected float SQLite cell, got {type(value).__name__}")
    return float(value)


def _cell_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected string SQLite cell, got {type(value).__name__}")
    return value


def _cell_opt_str(value: object) -> str | None:
    if value is None:
        return None
    return _cell_str(value)


def upsert_subscription_balance(conn: sqlite3.Connection, balance: SubscriptionBalance) -> bool:
    if balance.observed_at is None or not balance.windows:
        return False
    observed_str = format_utc_us(balance.observed_at)
    expires_at = balance.expires_at
    if expires_at is None or expires_at <= balance.observed_at:
        expires_at = balance.observed_at + _DEFAULT_FALLBACK_TTL
    expires_str = format_utc_us(expires_at)
    windows_json = json.dumps(
        [w.model_dump(mode="json") for w in balance.windows],
        separators=(",", ":"),
        sort_keys=True,
    )

    def _write() -> bool:
        existing = object_of(
            conn.execute(
                "SELECT observed_at FROM subscription_balances WHERE provider = ? AND account = ?",
                (balance.provider, balance.account),
            ).fetchone
        )
        if existing is not None and not is_newer_or_equal_ts(
            observed_str, _cell_str(_row_tuple(existing)[0])
        ):
            return False
        _ = conn.execute(
            """
            INSERT INTO subscription_balances (
                provider, account, source_host, observed_at, expires_at, windows_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, account) DO UPDATE SET
                source_host = excluded.source_host,
                observed_at = excluded.observed_at,
                expires_at = excluded.expires_at,
                windows_json = excluded.windows_json
            """,
            (
                balance.provider,
                balance.account,
                balance.node,
                observed_str,
                expires_str,
                windows_json,
            ),
        )
        _ = append_sync_event(
            conn,
            kind="subscription_balance",
            entity_key=f"{balance.provider}:{balance.account}",
            payload={
                "provider": balance.provider,
                "account": balance.account,
                "source_host": balance.node,
                "observed_at": observed_str,
                "expires_at": expires_str,
                "windows_json": windows_json,
            },
            updated_at=observed_str,
            compact_entity=True,
        )
        return True

    if conn.in_transaction:
        return _write()
    with conn:
        return _write()


def _is_provider(value: str) -> TypeGuard[SubscriptionProvider]:
    return value in ("codex", "claude", "antigravity")


def read_subscription_balances(
    conn: sqlite3.Connection, *, source_host: str | None = None
) -> tuple[SubscriptionBalance, ...]:
    if source_host is None:
        raw_rows = object_sequence(
            conn.execute(
                """
                SELECT provider, account, source_host, observed_at, expires_at, windows_json
                FROM subscription_balances
                ORDER BY provider ASC, account ASC
                """
            ).fetchall()
        )
    else:
        raw_rows = object_sequence(
            conn.execute(
                """
                SELECT provider, account, source_host, observed_at, expires_at, windows_json
                FROM subscription_balances
                WHERE source_host = ?
                ORDER BY provider ASC, account ASC
                """,
                (source_host,),
            ).fetchall()
        )
    balances: list[SubscriptionBalance] = []
    for raw in raw_rows:
        row = _row_tuple(raw)
        provider = _cell_str(row[0])
        account = _cell_str(row[1])
        node = _cell_str(row[2])
        observed_raw = _cell_str(row[3])
        expires_raw = _cell_opt_str(row[4])
        windows_raw = _cell_str(row[5])
        observed_dt = parse_utc_iso(observed_raw)
        if observed_dt is None:
            _log.debug(
                "Skipping subscription balance %s/%s with invalid timestamp", provider, account
            )
            continue
        expires_dt = parse_utc_iso(expires_raw) if expires_raw is not None else None
        if expires_dt is None or expires_dt <= observed_dt:
            expires_dt = observed_dt + _DEFAULT_FALLBACK_TTL
        try:
            windows = _WINDOWS_ADAPTER.validate_json(windows_raw)
            if not windows or not _is_provider(provider):
                continue
            balances.append(
                SubscriptionBalance(
                    provider=provider,
                    account=account,
                    node=node,
                    observed_at=observed_dt,
                    expires_at=expires_dt,
                    windows=windows,
                )
            )
        except (ValidationError, ValueError):
            _log.debug("Skipping unvalidated subscription balance row %s/%s", provider, account)
            continue
    return tuple(balances)


def _read_private_balance_file(
    path: Path,
    *,
    local_node: str,
    uid: int,
    now: datetime,
) -> SubscriptionBalance | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            attrs = os.fstat(stream.fileno())
            if attrs.st_uid != uid or attrs.st_mode != stat.S_IFREG | 0o600 or attrs.st_nlink != 1:
                return None
            raw = stream.read(_MAX_RECEIPT_BYTES + 1)
        if len(raw) > _MAX_RECEIPT_BYTES:
            return None
        balance = SubscriptionBalance.model_validate_json(raw)
    except (OSError, ValueError):
        return None
    if (
        balance.node != local_node
        or balance.observed_at is None
        or balance.observed_at > now
        or not balance.windows
    ):
        return None
    return balance


def seed_subscription_balances_from_dir(
    conn: sqlite3.Connection,
    directory: Path,
    *,
    local_node: str,
    uid: int,
    now: datetime,
) -> int:
    if not directory.is_dir():
        return 0
    try:
        parent = directory.lstat()
    except OSError:
        return 0
    if parent.st_uid != uid or parent.st_mode != stat.S_IFDIR | 0o700:
        return 0
    seeded = 0
    for path in sorted(directory.glob("*.json")):
        balance = _read_private_balance_file(path, local_node=local_node, uid=uid, now=now)
        if balance is not None and upsert_subscription_balance(conn, balance):
            seeded += 1
    return seeded


@dataclass(frozen=True, slots=True)
class UsageHourlyInput:
    host: str
    hour_utc: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cache_metered_input_tokens: int
    cost_usd: float
    subscription_cost_usd: float
    request_count: int
    updated_at: str

    def to_outbox_payload(self) -> dict[str, object]:
        return {
            "host": self.host,
            "hour_utc": self.hour_utc,
            "provider": self.provider,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_metered_input_tokens": self.cache_metered_input_tokens,
            "cost_usd": self.cost_usd,
            "subscription_cost_usd": self.subscription_cost_usd,
            "request_count": self.request_count,
            "updated_at": self.updated_at,
        }


def sync_local_usage_hours(
    conn: sqlite3.Connection,
    *,
    host: str,
    hours: Sequence[str],
    rows: Sequence[UsageHourlyInput],
    updated_at: str,
) -> int:
    target_hours = tuple(dict.fromkeys(hours))
    if not target_hours:
        return 0
    placeholders = ",".join("?" for _ in target_hours)
    existing_rows = object_sequence(
        conn.execute(
            f"""
            SELECT hour_utc, provider, model, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, cache_metered_input_tokens,
                   cost_usd, subscription_cost_usd, request_count
            FROM local_usage_hourly
            WHERE host = ? AND hour_utc IN ({placeholders})
            """,  # noqa: S608
            (host, *target_hours),
        ).fetchall()
    )
    existing_by_key: dict[
        tuple[str, str, str], tuple[int, int, int, int, int, float, float, int]
    ] = {}
    for raw in existing_rows:
        row = _row_tuple(raw)
        key = (_cell_str(row[0]), _cell_str(row[1]), _cell_str(row[2]))
        existing_by_key[key] = (
            _cell_int(row[3]),
            _cell_int(row[4]),
            _cell_int(row[5]),
            _cell_int(row[6]),
            _cell_int(row[7]),
            round(_cell_float(row[8]), 6),
            round(_cell_float(row[9]), 6),
            _cell_int(row[10]),
        )

    desired: dict[tuple[str, str, str], UsageHourlyInput] = {}
    for item in rows:
        if item.host != host or item.hour_utc not in target_hours:
            continue
        desired[(item.hour_utc, item.provider, item.model)] = item

    for key in existing_by_key:
        if key not in desired:
            desired[key] = UsageHourlyInput(
                host=host,
                hour_utc=key[0],
                provider=key[1],
                model=key[2],
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
                cache_write_tokens=0,
                cache_metered_input_tokens=0,
                cost_usd=0.0,
                subscription_cost_usd=0.0,
                request_count=0,
                updated_at=updated_at,
            )

    def _write() -> int:
        emitted = 0
        for key, item in sorted(desired.items()):
            metrics = (
                item.input_tokens,
                item.output_tokens,
                item.cache_read_tokens,
                item.cache_write_tokens,
                item.cache_metered_input_tokens,
                round(item.cost_usd, 6),
                round(item.subscription_cost_usd, 6),
                item.request_count,
            )
            if existing_by_key.get(key) == metrics:
                continue
            _ = conn.execute(
                """
                INSERT INTO local_usage_hourly (
                    host, hour_utc, provider, model, input_tokens, output_tokens,
                    cache_read_tokens, cache_write_tokens, cache_metered_input_tokens,
                    cost_usd, subscription_cost_usd, request_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(host, hour_utc, provider, model) DO UPDATE SET
                    input_tokens = excluded.input_tokens,
                    output_tokens = excluded.output_tokens,
                    cache_read_tokens = excluded.cache_read_tokens,
                    cache_write_tokens = excluded.cache_write_tokens,
                    cache_metered_input_tokens = excluded.cache_metered_input_tokens,
                    cost_usd = excluded.cost_usd,
                    subscription_cost_usd = excluded.subscription_cost_usd,
                    request_count = excluded.request_count,
                    updated_at = excluded.updated_at
                """,
                (
                    item.host,
                    item.hour_utc,
                    item.provider,
                    item.model,
                    item.input_tokens,
                    item.output_tokens,
                    item.cache_read_tokens,
                    item.cache_write_tokens,
                    item.cache_metered_input_tokens,
                    round(item.cost_usd, 6),
                    round(item.subscription_cost_usd, 6),
                    item.request_count,
                    item.updated_at,
                ),
            )
            _ = append_sync_event(
                conn,
                kind="usage_hourly",
                entity_key=f"{item.host}:{item.hour_utc}:{item.provider}:{item.model}",
                payload=item.to_outbox_payload(),
                updated_at=item.updated_at,
                compact_entity=True,
            )
            emitted += 1
        return emitted

    if conn.in_transaction:
        return _write()
    with conn:
        return _write()


@dataclass(frozen=True, slots=True)
class ClusterUsageSummary:
    has_usage_data: bool
    tokens: StatsTokens
    cost_usd: float
    subscription_cost_usd: float
    openai_cost_usd: float
    anthropic_cost_usd: float
    google_cost_usd: float
    earliest_hour_utc: datetime | None


def read_cluster_usage_summary(
    conn: sqlite3.Connection,
    *,
    local_host: str,
    cutoff_hour_utc: str,
    end_hour_utc: str,
) -> ClusterUsageSummary:
    exists_raw = object_of(
        conn.execute(
            """
            SELECT
                EXISTS(SELECT 1 FROM local_usage_hourly)
                OR EXISTS(SELECT 1 FROM peer_usage_hourly_cache)
            """
        ).fetchone
    )
    has_data = bool(_cell_int(_row_tuple(exists_raw)[0])) if exists_raw is not None else False
    if not has_data:
        return ClusterUsageSummary(
            has_usage_data=False,
            tokens=StatsTokens(input=0, output=0, cache_read=0, cache_hit_pct=None),
            cost_usd=0.0,
            subscription_cost_usd=0.0,
            openai_cost_usd=0.0,
            anthropic_cost_usd=0.0,
            google_cost_usd=0.0,
            earliest_hour_utc=None,
        )

    earliest_raw = object_of(
        conn.execute(
            "SELECT MIN(hour_utc) FROM peer_usage_hourly_cache WHERE host != ?",
            (local_host,),
        ).fetchone
    )
    earliest_str = _cell_opt_str(_row_tuple(earliest_raw)[0]) if earliest_raw is not None else None
    earliest_dt = parse_utc_iso(earliest_str) if earliest_str is not None else None

    agg_raw = object_of(
        conn.execute(
            """
            SELECT
                COALESCE(SUM(input_tokens), 0),
                COALESCE(SUM(output_tokens), 0),
                COALESCE(SUM(cache_read_tokens), 0),
                COALESCE(SUM(cache_metered_input_tokens), 0),
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(SUM(subscription_cost_usd), 0.0),
                COALESCE(SUM(CASE WHEN provider = 'openai' THEN cost_usd ELSE 0.0 END), 0.0),
                COALESCE(SUM(CASE WHEN provider = 'anthropic' THEN cost_usd ELSE 0.0 END), 0.0),
                COALESCE(SUM(CASE WHEN provider = 'google' THEN cost_usd ELSE 0.0 END), 0.0)
            FROM (
                SELECT provider, input_tokens, output_tokens, cache_read_tokens,
                       cache_metered_input_tokens, cost_usd, subscription_cost_usd
                FROM local_usage_hourly
                WHERE host = ? AND hour_utc >= ? AND hour_utc <= ?
                UNION ALL
                SELECT provider, input_tokens, output_tokens, cache_read_tokens,
                       cache_metered_input_tokens, cost_usd, subscription_cost_usd
                FROM peer_usage_hourly_cache
                WHERE host != ? AND hour_utc >= ? AND hour_utc <= ?
            )
            """,
            (local_host, cutoff_hour_utc, end_hour_utc, local_host, cutoff_hour_utc, end_hour_utc),
        ).fetchone
    )
    row = _row_tuple(agg_raw)
    input_tokens = max(0, _cell_int(row[0]))
    output_tokens = max(0, _cell_int(row[1]))
    cache_read = max(0, _cell_int(row[2]))
    cache_metered = max(0, _cell_int(row[3]))
    cache_hit_pct = (
        round(min(100.0, max(0.0, cache_read / cache_metered * 100.0)), 2)
        if cache_metered > 0
        else None
    )
    return ClusterUsageSummary(
        has_usage_data=True,
        tokens=StatsTokens(
            input=input_tokens,
            output=output_tokens,
            cache_read=cache_read,
            cache_hit_pct=cache_hit_pct,
        ),
        cost_usd=round(max(0.0, _cell_float(row[4])), 6),
        subscription_cost_usd=round(max(0.0, _cell_float(row[5])), 6),
        openai_cost_usd=round(max(0.0, _cell_float(row[6])), 6),
        anthropic_cost_usd=round(max(0.0, _cell_float(row[7])), 6),
        google_cost_usd=round(max(0.0, _cell_float(row[8])), 6),
        earliest_hour_utc=earliest_dt,
    )


@dataclass(frozen=True, slots=True)
class TurnActivityHourlyInput:
    host: str
    hour_utc: str
    agent_ids: tuple[str, ...]
    started_count: int
    completed_count: int
    failed_count: int
    reconciliation_required_count: int
    updated_at: str


def upsert_local_turn_activity_hour(
    conn: sqlite3.Connection, item: TurnActivityHourlyInput
) -> bool:
    agent_ids_json = json.dumps(sorted(set(item.agent_ids)), separators=(",", ":"))

    def _write() -> bool:
        existing = object_of(
            conn.execute(
                """
                SELECT agent_ids_json, started_count, completed_count,
                       failed_count, reconciliation_required_count
                FROM local_turn_activity_hourly
                WHERE host = ? AND hour_utc = ?
                """,
                (item.host, item.hour_utc),
            ).fetchone
        )
        if existing is not None:
            row = _row_tuple(existing)
            if (
                _cell_str(row[0]) == agent_ids_json
                and _cell_int(row[1]) == item.started_count
                and _cell_int(row[2]) == item.completed_count
                and _cell_int(row[3]) == item.failed_count
                and _cell_int(row[4]) == item.reconciliation_required_count
            ):
                return False
        _ = conn.execute(
            """
            INSERT INTO local_turn_activity_hourly (
                host, hour_utc, agent_ids_json, started_count, completed_count,
                failed_count, reconciliation_required_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(host, hour_utc) DO UPDATE SET
                agent_ids_json = excluded.agent_ids_json,
                started_count = excluded.started_count,
                completed_count = excluded.completed_count,
                failed_count = excluded.failed_count,
                reconciliation_required_count = excluded.reconciliation_required_count,
                updated_at = excluded.updated_at
            """,
            (
                item.host,
                item.hour_utc,
                agent_ids_json,
                item.started_count,
                item.completed_count,
                item.failed_count,
                item.reconciliation_required_count,
                item.updated_at,
            ),
        )
        _ = append_sync_event(
            conn,
            kind="turn_activity_hourly",
            entity_key=f"{item.host}:{item.hour_utc}",
            payload={
                "host": item.host,
                "hour_utc": item.hour_utc,
                "agent_ids_json": agent_ids_json,
                "started_count": item.started_count,
                "completed_count": item.completed_count,
                "failed_count": item.failed_count,
                "reconciliation_required_count": item.reconciliation_required_count,
                "updated_at": item.updated_at,
            },
            updated_at=item.updated_at,
            compact_entity=True,
        )
        return True

    if conn.in_transaction:
        return _write()
    with conn:
        return _write()


@dataclass(frozen=True, slots=True)
class PeerTurnActivitySummary:
    agent_ids: frozenset[str]
    started: int
    completed: int
    failed: int
    reconciliation_required: int
    earliest_hour_utc: datetime | None


def read_peer_turn_activity(
    conn: sqlite3.Connection,
    *,
    local_host: str,
    cutoff_hour_utc: str,
    end_hour_utc: str,
) -> PeerTurnActivitySummary:
    earliest_raw = object_of(
        conn.execute(
            "SELECT MIN(hour_utc) FROM peer_turn_activity_hourly_cache WHERE host != ?",
            (local_host,),
        ).fetchone
    )
    earliest_str = _cell_opt_str(_row_tuple(earliest_raw)[0]) if earliest_raw is not None else None
    earliest_dt = parse_utc_iso(earliest_str) if earliest_str is not None else None

    rows = object_sequence(
        conn.execute(
            """
            SELECT agent_ids_json, started_count, completed_count,
                   failed_count, reconciliation_required_count
            FROM peer_turn_activity_hourly_cache
            WHERE host != ? AND hour_utc >= ? AND hour_utc <= ?
            """,
            (local_host, cutoff_hour_utc, end_hour_utc),
        ).fetchall()
    )
    agents: set[str] = set()
    started = 0
    completed = 0
    failed = 0
    reconciling = 0
    for raw in rows:
        row = _row_tuple(raw)
        parsed_ids: object
        try:
            parsed_ids = object_of(json.loads, _cell_str(row[0]))
        except ValueError:
            parsed_ids = ()
        if is_object_list(parsed_ids):
            for entry in parsed_ids:
                if isinstance(entry, str) and entry:
                    agents.add(entry)
        started += max(0, _cell_int(row[1]))
        completed += max(0, _cell_int(row[2]))
        failed += max(0, _cell_int(row[3]))
        reconciling += max(0, _cell_int(row[4]))
    return PeerTurnActivitySummary(
        agent_ids=frozenset(agents),
        started=started,
        completed=completed,
        failed=failed,
        reconciliation_required=reconciling,
        earliest_hour_utc=earliest_dt,
    )


def read_peer_running_count(conn: sqlite3.Connection, *, local_host: str) -> int:
    raw = object_of(
        conn.execute(
            """
            SELECT COUNT(*)
            FROM peer_agent_summary_cache
            WHERE host != ? AND archived = 0 AND status = 'running'
            """,
            (local_host,),
        ).fetchone
    )
    return max(0, _cell_int(_row_tuple(raw)[0])) if raw is not None else 0
