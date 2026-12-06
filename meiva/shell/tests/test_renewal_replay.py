from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import cast

import psycopg
import pytest
from psycopg.rows import TupleRow

from base.agents.context import MeivaContext
from base.agents.context.clients import ClientSet
from base.agents.context.identity import AgentIdentity
from base.db import Database
from base.db.tests.lost_ack import LostAckPool
from meiva.sdk_surface import process_context
from meiva.shell.session_env import SessionHost
from meiva.shell.sessions import ShellSessions, open_sessions, renew


class _LostRenewalAck:
    def __init__(self, database: Database, after_commit: Callable[[], None]) -> None:
        self._database = database
        self._after_commit = after_commit
        self._fault = LostAckPool(self, lose_on=1, message="renewal commit acknowledgement lost")

    def connection(self, timeout: float | None = None) -> psycopg.Connection[TupleRow]:
        del timeout
        return self._database.connect()

    @contextmanager
    def connect(self) -> Generator[psycopg.Connection[TupleRow]]:
        try:
            with self._fault.connection() as conn:
                yield conn
        except psycopg.OperationalError:
            self._after_commit()
            raise


def _renewal_rows(
    database: Database, agent_id: int, session_id: int
) -> list[tuple[datetime, datetime, object]]:
    with database.connect() as conn:
        return conn.execute(
            "SELECT prev_expires_at, new_expires_at, renewal_id FROM agent_shell_ttl_renewals "
            "WHERE agent_id = %s AND session_id = %s ORDER BY id",
            (agent_id, session_id),
        ).fetchall()


@pytest.mark.parametrize("after_commit", ["unchanged", "reaped", "renewed"])
def test_renewal_replays_its_committed_deadline(
    after_commit: str,
    live_shell: ShellSessions,
    live_host: SessionHost,
    database: Database,
    tmp_path: Path,
) -> None:
    session_id, _ = live_shell.create("renew", cwd=tmp_path, ttl=120, host=live_host)
    agent_id = live_shell.agent_id
    committed: list[datetime] = []

    def intervene_after_commit() -> None:
        (row,) = _renewal_rows(database, agent_id, session_id)
        committed.append(row[1])
        if after_commit == "reaped":
            with database.connect() as conn:
                _ = conn.execute(
                    "DELETE FROM agent_shell_ttls WHERE agent_id = %s AND session_id = %s",
                    (agent_id, session_id),
                )
        if after_commit == "renewed":
            committed.append(live_shell.renew(session_id, 240))

    renewing = ShellSessions(
        backend=live_shell.backend,
        database=cast(Database, _LostRenewalAck(database, intervene_after_commit)),
        agent_id=agent_id,
    )
    assert renewing.renew(session_id, 180) == committed[0]
    rows = _renewal_rows(database, agent_id, session_id)
    assert [expiry for _, expiry, _ in rows] == committed
    assert all(renewal_id is not None for _, _, renewal_id in rows)

    with database.connect() as conn:
        state = conn.execute(
            "SELECT renewals, expires_at FROM agent_shell_ttls "
            "WHERE agent_id = %s AND session_id = %s",
            (agent_id, session_id),
        ).fetchone()
    assert state == (None if after_commit == "reaped" else (len(committed), committed[-1]))


def test_concurrent_renewals_commit_separate_receipts(
    live_shell: ShellSessions, live_host: SessionHost, database: Database, tmp_path: Path
) -> None:
    session_id, _ = live_shell.create("parallel", cwd=tmp_path, ttl=120, host=live_host)
    with ThreadPoolExecutor(max_workers=2) as executor:
        short = executor.submit(live_shell.renew, session_id, 180)
        longer = executor.submit(live_shell.renew, session_id, 240)
        returned = {short.result(), longer.result()}

    rows = _renewal_rows(database, live_shell.agent_id, session_id)
    assert len(rows) == 2
    assert {expiry for _, expiry, _ in rows} == returned
    assert len({renewal_id for _, _, renewal_id in rows}) == 2
    assert rows[0][1] == rows[1][0]


def test_shell_renewal_uses_only_the_existing_context_dependencies(
    live_shell: ShellSessions,
    live_host: SessionHost,
    database: Database,
    unit_home: Path,
    tmp_path: Path,
) -> None:
    agent_id = live_shell.agent_id
    process_context.bind_context(
        MeivaContext(
            meiva_home=unit_home,
            clients=ClientSet(database=lambda: database),
            identity=AgentIdentity(agent_id=agent_id, owns_loop=True),
        )
    )
    try:
        session_id, _ = open_sessions(agent_id).create(
            "context", cwd=tmp_path, ttl=120, host=live_host
        )
        expiry = renew(session_id, ttl=180)
    finally:
        _ = process_context.unbind_context()
    ((previous, current, renewal_id),) = _renewal_rows(database, agent_id, session_id)
    assert previous < current == expiry
    assert renewal_id is not None
