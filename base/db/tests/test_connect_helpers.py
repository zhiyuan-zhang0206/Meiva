# meiva:note
# `base.db` connection helpers read settings once and hand back a working connection / pool,
# so call sites stop hand-writing `psycopg.connect(settings.data_plane.db_url)`.
# These pin that the helpers read the live settings URL and pass options through.
# The tests also pin the database identity and statement timeout attached to sessions.

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any, NoReturn

import psycopg
import pytest
from psycopg import sql

from base import db
from base.config import settings
from base.db import Database, connections, pooled_session
from base.db import code_version_gate as gate
from base.host.exit_codes import CODE_BEHIND_MINIMUM_EXIT_CODE, hard_exit


def _session_direct_url(_config: object = None, **_kwargs: object) -> connections.DirectResolution:
    return connections.DirectResolution(url=settings.data_plane.db_url, is_direct=True)


def test_connect_runs_a_query(
    db_url: str,
    process_gate: gate.ProcessDbGate,
) -> None:
    with db.connect(gate=process_gate) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1")
        assert cur.fetchone() == (1,)


def test_connect_autocommit_passthrough(db_url: str, process_gate: gate.ProcessDbGate) -> None:
    with db.connect(autocommit=True, gate=process_gate) as conn:
        assert conn.autocommit is True


def test_connect_defaults_to_manual_commit(
    db_url: str,
    process_gate: gate.ProcessDbGate,
) -> None:
    with db.connect(gate=process_gate) as conn:
        assert conn.autocommit is False


def test_connect_url_bounds_statements_unless_unbounded(db_url: str) -> None:
    """Against a real Postgres named explicitly: the door delivers the 60s
    statement ceiling by default and none when the caller dials unbounded."""
    url = settings.data_plane.db_url
    with db.connect_url(url) as conn:
        assert conn.execute("SHOW statement_timeout").fetchone() == ("1min",)
    with db.connect_url(url, autocommit=True, unbounded=True) as conn:
        assert conn.autocommit is True
        assert conn.execute("SHOW statement_timeout").fetchone() == ("0",)


def test_pool_hands_out_working_connections(
    db_url: str,
    process_gate: gate.ProcessDbGate,
) -> None:
    pool = db.pool(gate=process_gate, min_size=1, max_size=2)
    try:
        with pool.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
    finally:
        pool.close()


# ── the code-version gate ────────────────────────────────────────────────────

_VERSION = 500
_PROCESS = "db-test"


class _Exited(BaseException):
    # meiva:note
    # What the test's exit raises: the process would have ended here, and the code it
    # asked for is on the exception.
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


@pytest.fixture
def _gated_process() -> list[int]:
    # meiva:note
    # The exit codes this process was asked to leave with. The gate takes the exit it
    # ends through, so the test hands it a recorder and no global is rewritten: the
    # loguru sinks and the stdlib handlers `hard_exit` closes stay the session's.
    return []


def _exit_raised(exits: list[int]) -> Callable[[int], NoReturn]:
    # meiva:note
    # An `end_process` that records the code and raises `_Exited` where a live process
    # would call `os._exit`.
    def end_process(code: int) -> NoReturn:
        exits.append(code)
        raise _Exited(code)

    return end_process


@pytest.fixture
def process_gate(_gated_process: list[int]) -> gate.ProcessDbGate:
    """The test process's explicit budget, with the original fixed version and identity."""
    return gate.ProcessDbGate(
        version=lambda: _VERSION, process=_PROCESS, end_process=_exit_raised(_gated_process)
    )


# ── the read schedule ────────────────────────────────────────────────────────


def test_an_exempt_process_never_reads_the_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    process_gate = gate.ProcessDbGate(
        process="cli",
        version=lambda: pytest.fail("the CLI needs no version"),
        exempt=True,
        end_process=hard_exit,
    )
    assert process_gate.checks_minimum() is False


# ── the verdict ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("minimum", [0, _VERSION - 1, _VERSION])
def test_a_compatible_process_accepts_the_minimum(
    process_gate: gate.ProcessDbGate, minimum: int, _gated_process: list[int]
) -> None:
    process_gate.observe_minimum(minimum)
    assert _gated_process == []


def test_a_stale_process_exits_before_accepting_the_minimum(
    process_gate: gate.ProcessDbGate, _gated_process: list[int]
) -> None:
    with pytest.raises(_Exited):
        process_gate.observe_minimum(_VERSION + 10)
    assert _gated_process == [CODE_BEHIND_MINIMUM_EXIT_CODE]
    assert process_gate.checks_minimum()


# ── the restore statement schedule (fake connection) ─────────────────────────


class _Cursor:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn
        self.description: tuple[object, ...] | None = ("60000", "app", conn.minimum)

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, query: Any, params: tuple[str, ...] = (), **kwargs: object) -> _Cursor:
        rendered = query.as_string(None) if isinstance(query, sql.Composable) else query
        self.conn.executed.append((rendered, params, kwargs))
        return self

    def nextset(self) -> bool | None:
        return None

    def fetchone(self) -> tuple[Any, ...] | None:
        return ("60000", self.conn.application_name, self.conn.minimum)


class _FakeConn:
    """Records every statement with its parameters, and answers the combined read
    with `minimum`."""

    def __init__(
        self,
        minimum: int,
        *,
        application_name: str = f"meiva:{_PROCESS}:v{_VERSION}",
        autocommit: bool = True,
    ) -> None:
        self.minimum = minimum
        self.application_name = application_name
        self.autocommit = autocommit
        self.executed: list[tuple[str, tuple[str, ...], dict[str, object]]] = []
        self.commits = 0

    def execute(self, query: Any, params: tuple[str, ...] = (), **kwargs: object) -> None:
        rendered = query.as_string(None) if isinstance(query, sql.Composable) else query
        self.executed.append((rendered, params, kwargs))

    def cursor(self, **_kwargs: object) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.commits += 1


def _expected_restore_sql(
    budget: str,
    application_name: str,
    *,
    with_minimum: bool,
    wrap_transaction: bool = True,
) -> str:
    quoted = sql.Literal(application_name).as_string(None)
    select = (
        f"SELECT set_config('statement_timeout', '60000', false), "
        f"set_config('application_name', {quoted}, false)"
    )
    if with_minimum:
        select = f"{select}, {gate.MINIMUM_CODE_VERSION_SQL}"
    if wrap_transaction:
        return f"BEGIN; {budget}; {select}; COMMIT;"
    return f"{budget}; {select}"


def test_the_restore_reads_the_minimum_on_every_borrow(
    process_gate: gate.ProcessDbGate,
) -> None:
    """The floor read and session scrub share one simple-protocol round trip."""
    conn = _FakeConn(minimum=0)
    restore: Any = pooled_session.restore_pooled_session

    restore(conn, gate=process_gate)
    restore(conn, gate=process_gate)
    restore(conn, gate=process_gate)

    budget, _ms = pooled_session.restore_budget_statement()
    expected = _expected_restore_sql(budget, process_gate.application_name(), with_minimum=True)
    assert conn.executed == [
        (expected, (), {"prepare": False}),
        (expected, (), {"prepare": False}),
        (expected, (), {"prepare": False}),
    ]
    assert conn.commits == 3


def test_non_autocommit_restore_omits_nested_begin_commit(
    process_gate: gate.ProcessDbGate,
) -> None:
    conn = _FakeConn(minimum=0, autocommit=False)
    restore: Any = pooled_session.restore_pooled_session

    restore(conn, gate=process_gate)

    budget, _ms = pooled_session.restore_budget_statement()
    expected = _expected_restore_sql(
        budget, process_gate.application_name(), with_minimum=True, wrap_transaction=False
    )
    assert conn.executed == [(expected, (), {"prepare": False})]
    assert conn.commits == 1


class _AsyncCursor(_Cursor):
    async def __aenter__(self) -> _AsyncCursor:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, query: Any, params: tuple[str, ...] = (), **kwargs: object
    ) -> _AsyncCursor:
        rendered = query.as_string(None) if isinstance(query, sql.Composable) else query
        self.conn.executed.append((rendered, params, kwargs))
        return self

    async def fetchone(self) -> tuple[Any, ...] | None:  # pyright: ignore[reportIncompatibleMethodOverride]
        return ("60000", self.conn.application_name, self.conn.minimum)


class _FakeAsyncConn(_FakeConn):
    async def execute(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, query: Any, params: tuple[str, ...] = (), **kwargs: object
    ) -> None:
        rendered = query.as_string(None) if isinstance(query, sql.Composable) else query
        self.executed.append((rendered, params, kwargs))

    def cursor(self, **_kwargs: object) -> _AsyncCursor:  # pyright: ignore[reportIncompatibleMethodOverride]
        return _AsyncCursor(self)

    async def commit(self) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.commits += 1


async def test_the_async_restore_follows_the_same_schedule(
    process_gate: gate.ProcessDbGate, _gated_process: list[int]
) -> None:
    conn = _FakeAsyncConn(minimum=0)
    restore: Any = pooled_session.restore_pooled_session_async

    await restore(conn, gate=process_gate)
    await restore(conn, gate=process_gate)
    await restore(conn, gate=process_gate)

    budget, _ms = pooled_session.restore_budget_statement()
    expected = _expected_restore_sql(budget, process_gate.application_name(), with_minimum=True)
    assert conn.executed == [
        (expected, (), {"prepare": False}),
        (expected, (), {"prepare": False}),
        (expected, (), {"prepare": False}),
    ]


def test_an_exempt_process_keeps_the_plain_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    process_gate = gate.ProcessDbGate(
        process="cli",
        version=lambda: pytest.fail("the CLI needs no version"),
        exempt=True,
        end_process=hard_exit,
    )
    conn = _FakeConn(minimum=10**9)
    restore: Any = pooled_session.restore_pooled_session

    restore(conn, gate=process_gate)

    budget, _ms = pooled_session.restore_budget_statement()
    expected = _expected_restore_sql(budget, "meiva:cli", with_minimum=False)
    assert conn.executed == [(expected, (), {"prepare": False})]


def test_restore_safely_quotes_application_name_literal() -> None:
    process_gate = gate.ProcessDbGate(
        process="odd'name",
        version=lambda: _VERSION,
        end_process=hard_exit,
    )
    conn = _FakeConn(minimum=0, application_name=process_gate.application_name())
    restore: Any = pooled_session.restore_pooled_session

    restore(conn, gate=process_gate)

    budget, _ms = pooled_session.restore_budget_statement()
    expected = _expected_restore_sql(budget, f"meiva:odd'name:v{_VERSION}", with_minimum=True)
    assert conn.executed == [(expected, (), {"prepare": False})]


# ── real Postgres ────────────────────────────────────────────────────────────


@pytest.fixture
def stored_minimum(db_conn: None) -> Iterator[int]:
    """The suite database's current `min_code_version`, restored when the test ends."""
    with psycopg.connect(settings.data_plane.db_url, autocommit=True) as conn:
        row = conn.execute("SELECT min_code_version FROM deployment_state WHERE id = 1").fetchone()
        assert row is not None
        original = int(row[0])
        try:
            yield original
        finally:
            conn.execute("UPDATE deployment_state SET min_code_version = %s", (original,))


def _set_minimum(value: int) -> None:
    with psycopg.connect(settings.data_plane.db_url, autocommit=True) as conn:
        conn.execute("UPDATE deployment_state SET min_code_version = %s", (value,))


def test_a_pooled_dial_at_the_stored_minimum_works_and_keeps_the_ceiling(
    process_gate: gate.ProcessDbGate, stored_minimum: int, _gated_process: list[int]
) -> None:
    """The combined statement is `SET statement_timeout` as an expression: after the
    read, the session carries the same 60s ceiling the plain restore gives."""
    _set_minimum(_VERSION)
    with db.connect(gate=process_gate) as conn:
        row = conn.execute("SHOW statement_timeout").fetchone()
        assert row is not None and row[0] == "1min"
        row = conn.execute("SHOW application_name").fetchone()
        assert row is not None and row[0] == f"meiva:{_PROCESS}:v{_VERSION}"
    assert _gated_process == []


def test_a_stale_pooled_dial_never_returns_a_connection(
    process_gate: gate.ProcessDbGate, stored_minimum: int, _gated_process: list[int]
) -> None:
    _set_minimum(_VERSION + 1)
    with pytest.raises(_Exited), db.connect(gate=process_gate):
        pytest.fail("a stale process obtained a database connection")
    assert _gated_process == [CODE_BEHIND_MINIMUM_EXIT_CODE]


async def test_async_restore_refuses_a_stale_borrow_immediately(
    process_gate: gate.ProcessDbGate, _gated_process: list[int]
) -> None:
    conn = _FakeAsyncConn(minimum=_VERSION)
    restore: Any = pooled_session.restore_pooled_session_async
    await restore(conn, gate=process_gate)
    conn.minimum += 1
    with pytest.raises(_Exited):
        await restore(conn, gate=process_gate)
    assert conn.commits == 1
    assert _gated_process == [CODE_BEHIND_MINIMUM_EXIT_CODE]


def test_a_dict_row_pool_borrows_through_the_gate(
    process_gate: gate.ProcessDbGate, stored_minimum: int, _gated_process: list[int]
) -> None:
    """The read builds its own tuple cursor, so a pool whose connections return
    dicts is not broken by it."""
    from psycopg.rows import dict_row

    _set_minimum(_VERSION)
    pool = db.pool(gate=process_gate, min_size=1, max_size=1, row_factory=dict_row, autocommit=True)
    try:
        with pool.connection() as conn:
            row = conn.execute("SELECT 1 AS one").fetchone()
        assert row == {"one": 1}
    finally:
        pool.close()
    assert _gated_process == []


async def test_the_async_restore_reads_the_stored_minimum(
    process_gate: gate.ProcessDbGate,
    stored_minimum: int,
    _gated_process: list[int],
) -> None:
    _set_minimum(_VERSION)
    restore: Any = pooled_session.restore_pooled_session_async
    async with await psycopg.AsyncConnection.connect(settings.data_plane.db_url) as aconn:
        await restore(aconn, gate=process_gate)
        cur = await aconn.execute("SHOW statement_timeout")
        row = await cur.fetchone()
        assert row is not None and row[0] == "1min"
        cur = await aconn.execute("SHOW application_name")
        app_row = await cur.fetchone()
        assert app_row is not None and app_row[0] == f"meiva:{_PROCESS}:v{_VERSION}"
    assert _gated_process == []


def test_sync_autocommit_restore_scrubs_and_reads_minimum_in_one_batch(
    process_gate: gate.ProcessDbGate,
    stored_minimum: int,
    _gated_process: list[int],
) -> None:
    from psycopg.pq import TransactionStatus

    _set_minimum(_VERSION)
    with psycopg.connect(settings.data_plane.db_url, autocommit=True) as conn:
        conn.execute("SET search_path = nowhere")
        conn.execute("SET statement_timeout = 0")
        conn.execute("SET application_name = ''")
        pooled_session.restore_pooled_session(conn, gate=process_gate)
        assert conn.info.transaction_status == TransactionStatus.IDLE
        assert conn.execute("SHOW statement_timeout").fetchone() == ("1min",)
        assert conn.execute("SHOW transaction_timeout").fetchone() == ("0",)
        assert conn.execute("SHOW application_name").fetchone() == (
            f"meiva:{_PROCESS}:v{_VERSION}",
        )
        search_path = conn.execute("SHOW search_path").fetchone()
        assert search_path is not None and search_path[0] != "nowhere"
    assert _gated_process == []


async def test_async_autocommit_restore_scrubs_and_reads_minimum_in_one_batch(
    process_gate: gate.ProcessDbGate,
    stored_minimum: int,
    _gated_process: list[int],
) -> None:
    from psycopg.pq import TransactionStatus
    from psycopg.rows import DictRow, dict_row

    _set_minimum(_VERSION)
    async with await psycopg.AsyncConnection[DictRow].connect(
        settings.data_plane.db_url, autocommit=True, row_factory=dict_row
    ) as aconn:
        await aconn.execute("SET search_path = nowhere")
        await aconn.execute("SET statement_timeout = 0")
        await aconn.execute("SET application_name = ''")
        await pooled_session.restore_pooled_session_async(aconn, gate=process_gate)
        assert aconn.info.transaction_status == TransactionStatus.IDLE
        assert await (await aconn.execute("SHOW statement_timeout")).fetchone() == {
            "statement_timeout": "1min"
        }
        assert await (await aconn.execute("SHOW transaction_timeout")).fetchone() == {
            "transaction_timeout": "0"
        }
        assert await (await aconn.execute("SHOW application_name")).fetchone() == {
            "application_name": f"meiva:{_PROCESS}:v{_VERSION}"
        }
        search_path = await (await aconn.execute("SHOW search_path")).fetchone()
        assert search_path is not None and search_path["search_path"] != "nowhere"
    assert _gated_process == []


def test_direct_application_dials_report_the_process_version(
    process_gate: gate.ProcessDbGate,
    monkeypatch: pytest.MonkeyPatch,
    stored_minimum: int,
    _gated_process: list[int],
) -> None:
    _set_minimum(_VERSION + 1)
    with db.connect(direct=True, gate=process_gate, direct_url=_session_direct_url) as conn:
        params = conn.info.get_parameters()
        assert params.get("application_name") == f"meiva:{_PROCESS}:v{_VERSION}"
    assert _gated_process == []


def test_an_exempt_process_dials_as_the_cli_without_a_version(
    monkeypatch: pytest.MonkeyPatch, stored_minimum: int, _gated_process: list[int]
) -> None:
    _set_minimum(_VERSION + 1)
    process_gate = gate.ProcessDbGate(
        process="cli",
        version=lambda: pytest.fail("the CLI needs no version"),
        exempt=True,
        end_process=hard_exit,
    )

    with db.connect(gate=process_gate) as conn:
        row = conn.execute("SHOW application_name").fetchone()
        assert row is not None and row[0] == "meiva:cli"
    assert _gated_process == []


def test_independent_handles_share_one_process_gate(
    stored_minimum: int,
    _gated_process: list[int],
) -> None:
    owner = gate.ProcessDbGate(
        version=lambda: _VERSION,
        process="test-process",
        end_process=_exit_raised(_gated_process),
    )
    _set_minimum(_VERSION)
    first = Database.from_settings(gate=owner)
    second = Database.from_settings(gate=owner)
    with first.connect() as conn:
        row = conn.execute("SHOW application_name").fetchone()
        assert row is not None and row[0] == f"meiva:test-process:v{_VERSION}"
    with second.connect() as conn:
        row = conn.execute("SHOW application_name").fetchone()
        assert row is not None and row[0] == f"meiva:test-process:v{_VERSION}"
    with Database.from_settings(gate=owner).connect() as conn:
        row = conn.execute("SHOW application_name").fetchone()
        assert row is not None and row[0] == f"meiva:test-process:v{_VERSION}"
    assert _gated_process == []


async def test_sync_and_async_pool_callbacks_retain_the_same_gate(
    stored_minimum: int,
    _gated_process: list[int],
) -> None:
    from psycopg_pool import AsyncConnectionPool

    owner = gate.ProcessDbGate(
        version=lambda: _VERSION,
        process="test-process",
        end_process=_exit_raised(_gated_process),
    )
    _set_minimum(_VERSION)
    first = Database.from_settings(gate=owner).pool(min_size=1, max_size=1)
    second = Database.from_settings(gate=owner).async_pool(
        AsyncConnectionPool, min_size=1, max_size=1, timeout=5
    )
    try:
        await second.open(wait=True)
        with first.connection() as conn:
            row = conn.execute("SHOW application_name").fetchone()
            assert row is not None and row[0] == f"meiva:test-process:v{_VERSION}"
        async with second.connection() as aconn:
            cur = await aconn.execute("SHOW application_name")
            row = await cur.fetchone()
            assert row is not None and row[0] == f"meiva:test-process:v{_VERSION}"
    finally:
        await second.close()
        first.close()
    other = gate.ProcessDbGate(
        version=lambda: _VERSION, process="other-process", end_process=hard_exit
    )
    assert other.checks_minimum() is True


def test_exempt_process_owner_never_needs_a_loaded_code_version() -> None:
    def no_version() -> int:
        raise AssertionError("an exempt CLI must not resolve Git")

    owner = gate.ProcessDbGate(
        version=no_version, process="cli", exempt=True, end_process=hard_exit
    )
    assert owner.application_name() == "meiva:cli"
    assert owner.checks_minimum() is False
