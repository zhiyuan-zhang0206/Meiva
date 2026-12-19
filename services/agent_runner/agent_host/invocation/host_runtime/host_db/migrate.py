from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from base.db.sqlite.write import read_transaction, write_transaction
from services.agent_runner.agent_host.invocation.host_local import (
    HOST_DB_BUSY_TIMEOUT_MS,
    HOST_DB_FILENAME,
)

from .schema import ensure_host_schema


@contextmanager
def host_db_connection(
    host_db: Path,
    *,
    timeout_s: float = 5.0,
    read_only: bool = False,
    darwin: bool = False,
) -> Generator[sqlite3.Connection]:
    effective_timeout_s = max(timeout_s, HOST_DB_BUSY_TIMEOUT_MS / 1000.0)
    busy_timeout_ms = max(HOST_DB_BUSY_TIMEOUT_MS, int(effective_timeout_s * 1000))
    if read_only:
        with read_transaction(host_db, timeout_s=effective_timeout_s) as conn:
            _ = conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            yield conn
        return
    with write_transaction(host_db, darwin=darwin, timeout_s=effective_timeout_s) as conn:
        _ = conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        yield conn


def ensure_host_db(
    state_dir: Path,
    *,
    darwin: bool = False,
    timeout_s: float = 5.0,
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    host_db = state_dir / HOST_DB_FILENAME
    with host_db_connection(host_db, darwin=darwin, timeout_s=timeout_s) as conn:
        host_db.chmod(0o600)
        ensure_host_schema(conn)
    return host_db
