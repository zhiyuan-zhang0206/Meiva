from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from mmhr.agent_host.invocation.host_local import (
    HOST_DB_BUSY_TIMEOUT_MS,
    HOST_DB_FILENAME,
)
from mmhr.storage.schemas.host import HOST_DB, host_db_at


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
        with HOST_DB.read(host_db, timeout_s=effective_timeout_s) as conn:
            _ = conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            yield conn
        return
    with HOST_DB.write(host_db, darwin=darwin, timeout_s=effective_timeout_s) as conn:
        _ = conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        yield conn


def ensure_host_db(
    state_dir: Path,
    *,
    meiva_home: Path | None = None,
    darwin: bool = False,
    timeout_s: float = 5.0,
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    host_db = state_dir / HOST_DB_FILENAME
    effective_timeout_s = max(timeout_s, HOST_DB_BUSY_TIMEOUT_MS / 1000.0)
    schema = HOST_DB if meiva_home is None else host_db_at(meiva_home)
    schema.ensure(host_db, darwin=darwin, timeout_s=effective_timeout_s)
    return host_db


def migrate_host_db(host_db: Path, *, meiva_home: Path, darwin: bool) -> None:
    """Bring an existing host.db to this code's version.

    A starting Host calls this under its instance lock and before its first read, because every
    read refuses a database of another version.
    """
    if host_db.is_file():
        _ = host_db_at(meiva_home).migrate_existing(
            host_db, darwin=darwin, timeout_s=HOST_DB_BUSY_TIMEOUT_MS / 1000.0
        )
