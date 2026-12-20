from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TypeGuard

from pydantic import TypeAdapter, ValidationError

from base.api_contracts.host.status import (
    SubscriptionBalance,
    SubscriptionProvider,
    SubscriptionWindow,
)
from base.host.boundary.untyped import object_of, object_sequence

_log = logging.getLogger(__name__)
_DEFAULT_FALLBACK_TTL = timedelta(minutes=30)
_WINDOWS_ADAPTER: TypeAdapter[tuple[SubscriptionWindow, ...]] = TypeAdapter(
    tuple[SubscriptionWindow, ...]
)


def parse_utc_iso(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def format_utc_us(at: datetime) -> str:
    utc = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return utc.isoformat(timespec="microseconds").replace("+00:00", "Z")


def hour_utc_str(at: datetime) -> str:
    utc = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return utc.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00:00Z")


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


def upsert_subscription_balance(
    conn: sqlite3.Connection,
    balance: SubscriptionBalance,
    *,
    local_host: str,
) -> bool:
    """Store the Host's current account reading and discard prior account readings."""
    if balance.node != local_host:
        raise ValueError("Subscription balance belongs to another Host")
    if balance.observed_at is None or not balance.windows:
        return False
    observed_at = balance.observed_at
    observed_str = format_utc_us(observed_at)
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
                "SELECT observed_at FROM subscription_balances WHERE provider = ? AND account = ? AND source_host = ?",
                (balance.provider, balance.account, local_host),
            ).fetchone
        )
        if existing is not None and observed_at < datetime.fromisoformat(
            _cell_str(_row_tuple(existing)[0])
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
        discard_prior_subscription_accounts(
            conn, provider=balance.provider, local_host=local_host, account=balance.account
        )
        return True

    if conn.in_transaction:
        return _write()
    with conn:
        return _write()


def discard_prior_subscription_accounts(
    conn: sqlite3.Connection,
    *,
    provider: SubscriptionProvider,
    local_host: str,
    account: str | None,
) -> None:
    """Discard other accounts, or all of this provider's accounts after sign-out."""
    statement = """
        DELETE FROM subscription_balances
        WHERE provider = ? AND source_host = ? AND (? IS NULL OR account <> ?)
    """
    args = (provider, local_host, account, account)
    if conn.in_transaction:
        _ = conn.execute(statement, args)
    else:
        with conn:
            _ = conn.execute(statement, args)


def _is_provider(value: str) -> TypeGuard[SubscriptionProvider]:
    return value in ("codex", "claude", "antigravity")


def read_subscription_balances(
    conn: sqlite3.Connection, *, source_host: str
) -> tuple[SubscriptionBalance, ...]:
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
