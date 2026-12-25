"""Regression tests for `RosterFlagsCache` sequence guards against stale concurrent writes."""

from __future__ import annotations

from pathlib import Path
from threading import Event, Lock, Thread, get_ident
from uuid import uuid4

from base.db.sqlite.schema import ensure_database
from meiva_meta_harness.agent_host.invocation.hosted.roster_flags import RosterFlagsCache
from meiva_meta_harness.agent_host.invocation.hosted.rows import (
    read_roster_flags,
    write_roster_flags,
)
from meiva_meta_harness.storage.schemas.host import HOST_DB


class _PauseOneThreadGate:
    """Exclusive commit gate that pauses one target thread once right before acquiring."""

    def __init__(self) -> None:
        self._lock = Lock()
        self.paused_thread_id: int | None = None
        self._armed = True
        self.paused = Event()
        self.release = Event()

    def __enter__(self) -> None:
        if self._armed and get_ident() == self.paused_thread_id:
            self._armed = False
            self.paused.set()
            if not self.release.wait(timeout=5.0):
                raise TimeoutError("timed out waiting to release paused sync")
        _ = self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


def _create_host_db(tmp_path: Path) -> Path:
    host_db = tmp_path / "host.db"
    ensure_database(host_db, HOST_DB, darwin=False, timeout_s=5.0)
    return host_db


def test_stale_sync_after_clear_is_rejected(tmp_path: Path) -> None:
    host_db = _create_host_db(tmp_path)
    agent = uuid4()
    with HOST_DB.write(host_db, darwin=False, timeout_s=5.0) as conn:
        write_roster_flags(conn, agent, (True, False))

    cache = RosterFlagsCache(
        host_db=host_db,
        darwin=False,
        timeout_s=5.0,
        commit_gate=Lock(),
    )
    stale_seq = cache.next_seq(agent)
    assert stale_seq == 1

    cache.clear(agent)
    with HOST_DB.read(host_db, timeout_s=5.0) as conn:
        assert read_roster_flags(conn) == {}

    # A late sync carrying seq=1 must neither re-insert the row nor dirty `_flags`.
    cache.sync(agent, (True, True), seq=stale_seq)
    with HOST_DB.read(host_db, timeout_s=5.0) as conn:
        assert read_roster_flags(conn) == {}

    # Proof that `_flags` stayed clean: a fresh sync with the same `(True, True)` writes the row.
    fresh_seq = cache.next_seq(agent)
    assert fresh_seq == 3
    cache.sync(agent, (True, True), seq=fresh_seq)
    with HOST_DB.read(host_db, timeout_s=5.0) as conn:
        assert read_roster_flags(conn) == {agent: (True, True)}


def test_concurrent_stale_sync_rechecks_seq_inside_commit_gate(tmp_path: Path) -> None:
    host_db = _create_host_db(tmp_path)
    agent = uuid4()
    with HOST_DB.write(host_db, darwin=False, timeout_s=5.0) as conn:
        write_roster_flags(conn, agent, (True, False))

    gate = _PauseOneThreadGate()
    cache = RosterFlagsCache(
        host_db=host_db,
        darwin=False,
        timeout_s=5.0,
        commit_gate=gate,
    )
    stale_seq = cache.next_seq(agent)
    assert stale_seq == 1

    start = Event()
    errors: list[BaseException] = []

    def _run_stale_sync() -> None:
        if not start.wait(timeout=5.0):
            errors.append(TimeoutError("timed out waiting to start stale sync"))
            return
        try:
            cache.sync(agent, (True, True), seq=stale_seq)
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    thread = Thread(target=_run_stale_sync, daemon=True)
    thread.start()
    gate.paused_thread_id = thread.ident
    start.set()

    try:
        # Wait until the stale sync has passed the outer lock check and reached `commit_gate`.
        assert gate.paused.wait(timeout=5.0)

        # `clear` advances seq to 2, deletes the DB row, and pops `_flags`.
        cache.clear(agent)
        with HOST_DB.read(host_db, timeout_s=5.0) as conn:
            assert read_roster_flags(conn) == {}
    finally:
        gate.release.set()
        thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert errors == []

    # The inner seq check inside `commit_gate` must have dropped the stale write.
    with HOST_DB.read(host_db, timeout_s=5.0) as conn:
        assert read_roster_flags(conn) == {}

    # Proof that `_flags` stayed clean: a fresh write with the same flags persists.
    fresh_seq = cache.next_seq(agent)
    assert fresh_seq == 3
    cache.sync(agent, (True, True), seq=fresh_seq)
    with HOST_DB.read(host_db, timeout_s=5.0) as conn:
        assert read_roster_flags(conn) == {agent: (True, True)}


def test_concurrent_stale_clear_rechecks_seq_inside_commit_gate(tmp_path: Path) -> None:
    host_db = _create_host_db(tmp_path)
    agent = uuid4()
    with HOST_DB.write(host_db, darwin=False, timeout_s=5.0) as conn:
        write_roster_flags(conn, agent, (True, False))

    gate = _PauseOneThreadGate()
    cache = RosterFlagsCache(
        host_db=host_db,
        darwin=False,
        timeout_s=5.0,
        commit_gate=gate,
    )
    start = Event()
    errors: list[BaseException] = []

    def _run_stale_clear() -> None:
        if not start.wait(timeout=5.0):
            errors.append(TimeoutError("timed out waiting to start stale clear"))
            return
        try:
            cache.clear(agent)
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    thread = Thread(target=_run_stale_clear, daemon=True)
    thread.start()
    gate.paused_thread_id = thread.ident
    start.set()

    try:
        # Wait until the stale clear has bumped seq to 1 and reached `commit_gate`.
        assert gate.paused.wait(timeout=5.0)

        # `sync` advances seq to 2, writes `(True, True)` to `host.db`, and updates `_flags`.
        fresh_seq = cache.next_seq(agent)
        assert fresh_seq == 2
        cache.sync(agent, (True, True), seq=fresh_seq)
        with HOST_DB.read(host_db, timeout_s=5.0) as conn:
            assert read_roster_flags(conn) == {agent: (True, True)}
    finally:
        gate.release.set()
        thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert errors == []

    # The inner seq check inside `commit_gate` must have dropped the stale clear.
    with HOST_DB.read(host_db, timeout_s=5.0) as conn:
        assert read_roster_flags(conn) == {agent: (True, True)}

    # Proof that `_flags` stayed at `(True, True)`: erasing the DB row directly leaves a
    # same-value sync deduped, while a changed value still writes through.
    with HOST_DB.write(host_db, darwin=False, timeout_s=5.0) as conn:
        write_roster_flags(conn, agent, (False, False))
    cache.sync(agent, (True, True), seq=cache.next_seq(agent))
    with HOST_DB.read(host_db, timeout_s=5.0) as conn:
        assert read_roster_flags(conn) == {}
    cache.sync(agent, (True, False), seq=cache.next_seq(agent))
    with HOST_DB.read(host_db, timeout_s=5.0) as conn:
        assert read_roster_flags(conn) == {agent: (True, False)}
