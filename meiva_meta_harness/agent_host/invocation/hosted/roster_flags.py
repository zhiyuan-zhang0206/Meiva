"""Single owner for the sparse `host_agent_roster_flags` index and its in-memory cache."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from uuid import UUID

from base.host.boundary.untyped import object_of
from meiva_meta_harness.storage.schemas.host import HOST_DB

from .rows import RosterFlags, read_roster_flags, reconcile_roster_flags, write_roster_flags


def read_agent_roster_flags(conn: Connection) -> RosterFlags:
    """Read `(user_shown, has_enabled_schedule)` from one open `agent.db` connection."""
    shown = (
        object_of(
            conn.execute(
                "SELECT 1 FROM user_chat_visibility WHERE singleton = 1 AND hidden = 0"
            ).fetchone
        )
        is not None
    )
    scheduled = (
        object_of(conn.execute("SELECT 1 FROM schedules WHERE enabled = 1 LIMIT 1").fetchone)
        is not None
    )
    return shown, scheduled


class RosterFlagsCache:
    """Sequence-guarded write-dedup cache mirroring `host_agent_roster_flags` in `host.db`."""

    def __init__(
        self,
        *,
        host_db: Path,
        darwin: bool,
        timeout_s: float,
        commit_gate: AbstractContextManager[object],
    ) -> None:
        self._host_db = host_db
        self._darwin = darwin
        self._timeout_s = timeout_s
        self._commit_gate = commit_gate
        self._lock = Lock()
        self._loaded = False
        self._flags: dict[UUID, RosterFlags] = {}
        self._seq: dict[UUID, int] = {}

    def merge_loaded(self, flags: Mapping[UUID, RosterFlags]) -> None:
        with self._lock:
            for agent, value in flags.items():
                if agent not in self._seq:
                    self._flags[agent] = value
            self._loaded = True

    def _ensure_loaded(self) -> None:
        with self._lock:
            if self._loaded:
                return
        with HOST_DB.read(self._host_db, timeout_s=self._timeout_s) as conn:
            flags = read_roster_flags(conn)
        self.merge_loaded(flags)

    def next_seq(self, agent: UUID) -> int:
        with self._lock:
            seq = self._seq.get(agent, 0) + 1
            self._seq[agent] = seq
            return seq

    def sync(self, agent: UUID, flags: RosterFlags, *, seq: int) -> None:
        """Persist `flags` iff `seq` is still latest and differs from the cached value."""
        self._ensure_loaded()
        with self._lock:
            if seq < self._seq.get(agent, 0):
                return
            if self._flags.get(agent, (False, False)) == flags:
                return
        # Acquire Rank 1 exclusive outside `_agent_locks` and `self._lock`.
        with self._commit_gate:
            with self._lock:
                if seq < self._seq.get(agent, 0):
                    return
                if self._flags.get(agent, (False, False)) == flags:
                    return
            with HOST_DB.write(
                self._host_db, darwin=self._darwin, timeout_s=self._timeout_s
            ) as conn:
                write_roster_flags(conn, agent, flags)
            with self._lock:
                if seq >= self._seq.get(agent, 0):
                    if flags == (False, False):
                        _ = self._flags.pop(agent, None)
                    else:
                        self._flags[agent] = flags

    def clear(self, agent: UUID) -> None:
        """Remove `agent`'s row from `host.db` and memory so a later return re-inserts it."""
        seq = self.next_seq(agent)
        with self._commit_gate:
            with self._lock:
                if seq < self._seq.get(agent, 0):
                    return
            with HOST_DB.write(
                self._host_db, darwin=self._darwin, timeout_s=self._timeout_s
            ) as conn:
                write_roster_flags(conn, agent, (False, False))
            with self._lock:
                if seq >= self._seq.get(agent, 0):
                    _ = self._flags.pop(agent, None)

    def reconcile(self, observed: Mapping[UUID, RosterFlags]) -> None:
        """Reconcile `host_agent_roster_flags` at boot for all scanned existing `agent.db` files."""
        with self._commit_gate:
            with HOST_DB.read(self._host_db, timeout_s=self._timeout_s) as conn:
                existing = read_roster_flags(conn)
            diffs = {
                agent: flags
                for agent, flags in observed.items()
                if existing.get(agent, (False, False)) != flags
            }
            if diffs:
                with HOST_DB.write(
                    self._host_db, darwin=self._darwin, timeout_s=self._timeout_s
                ) as conn:
                    reconcile_roster_flags(conn, diffs)
            with self._lock:
                for agent, flags in observed.items():
                    if agent not in self._seq:
                        if flags == (False, False):
                            _ = self._flags.pop(agent, None)
                        else:
                            self._flags[agent] = flags
                self._loaded = True
