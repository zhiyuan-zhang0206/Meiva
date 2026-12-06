"""Postgres connection policy, the `Database` handle and generic SQL primitives."""

import psycopg

from base.db.config import DbConfig as DbConfig
from base.db.connections import PG_KEEPALIVE_KWARGS as PG_KEEPALIVE_KWARGS
from base.db.connections import NoDatabaseAuthorityError as NoDatabaseAuthorityError
from base.db.connections import PlaceholderDbUrlError as PlaceholderDbUrlError
from base.db.connections import async_pool as async_pool
from base.db.connections import connect as connect
from base.db.connections import connect_url as connect_url
from base.db.connections import pool as pool
from base.db.handle import Database as Database
from base.db.pooled_session import PG_STATEMENT_TIMEOUT_SET_SQL as PG_STATEMENT_TIMEOUT_SET_SQL


def fetch_one[RowT](cur: psycopg.Cursor[RowT], context: str) -> RowT:
    """After `fetchone()`, assert there was a row — for
    `INSERT ... RETURNING` / aggregate queries where SQL contractually
    guarantees "exactly one row". `python -O` swallows assert, so we
    explicitly raise.

    `context` is a short tag from the caller (e.g. `"insert agent-1"`)
    — call sites are thin wrappers; the traceback pointing at the
    helper alone cannot tell which query failed; reading `cur.query`
    in the helper layer relies on unstable private API. In tests
    `assert` is fine; `python -O` does not run tests."""
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(f"expected exactly one row: {context}")
    return row
