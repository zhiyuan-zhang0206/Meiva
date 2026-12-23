"""OAuth clients nobody approved are bounded and expire; approved ones are left alone."""

import sqlite3
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import (
    ensure_host_db,
    host_db_connection,
    oauth_store,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.oauth_store import (
    MAX_UNAPPROVED_CLIENTS,
    UNAPPROVED_CLIENT_HOURS,
)

_START = datetime(2026, 12, 20, 10, 30, tzinfo=UTC)
_KEPT = timedelta(hours=UNAPPROVED_CLIENT_HOURS)


@pytest.fixture
def conn(tmp_path: Path) -> Generator[sqlite3.Connection]:
    with host_db_connection(ensure_host_db(tmp_path / "state")) as opened:
        yield opened


def _register(conn: sqlite3.Connection, name: str, at: datetime = _START) -> bool:
    record = oauth_store.register_oauth_client(
        conn,
        client_id=name,
        client_name="Cloud",
        redirect_uris=("https://example.invalid",),
        now=at.isoformat().replace("+00:00", "Z"),
    )
    return record is not None


def _approve(conn: sqlite3.Connection, name: str) -> None:
    oauth_store.issue_auth_code(
        conn,
        code_hash=f"code-{name}",
        client_id=name,
        redirect_uri="https://example.invalid",
        code_challenge="fixture",
        code_challenge_method="S256",
        scope="mcp:cluster",
        expires_at=_START.timestamp() + 300,
    )


def _exists(conn: sqlite3.Connection, name: str) -> bool:
    return oauth_store.get_oauth_client(conn, name) is not None


def test_a_full_table_refuses_new_clients_until_the_waiting_ones_expire(
    conn: sqlite3.Connection,
) -> None:
    assert all(_register(conn, f"waiting-{n}") for n in range(MAX_UNAPPROVED_CLIENTS))
    assert not _register(conn, "late", _START + _KEPT - timedelta(seconds=1))
    assert not _exists(conn, "late")
    assert _exists(conn, "waiting-0")
    assert _register(conn, "late", _START + _KEPT)
    assert not _exists(conn, "waiting-0")


def test_an_approval_makes_room_for_another_client(conn: sqlite3.Connection) -> None:
    assert all(_register(conn, f"waiting-{n}") for n in range(MAX_UNAPPROVED_CLIENTS))
    _approve(conn, "waiting-0")
    assert _register(conn, "next")
    assert not _register(conn, "one-more")


def test_approved_and_bound_clients_never_expire(conn: sqlite3.Connection) -> None:
    for name in ("approved", "signed-in", "bound", "abandoned"):
        assert _register(conn, name)
    _approve(conn, "approved")
    oauth_store.store_token(
        conn,
        token_hash="fixture-token",  # noqa: S106
        token_kind="refresh",  # noqa: S106
        client_id="signed-in",
        scope="mcp:cluster",
        expires_at=_START.timestamp() + 1,
        now="2026-12-20T10:30:00Z",
    )
    assert oauth_store.assign_client_agent(conn, "bound", "0190a000-0000-7000-8000-000000000001")
    assert _register(conn, "new", _START + 400 * _KEPT)
    kept = [name for name in ("approved", "signed-in", "bound", "abandoned") if _exists(conn, name)]
    assert kept == ["approved", "signed-in", "bound"]
