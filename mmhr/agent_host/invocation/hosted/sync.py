"""Host-local concurrency gates and versioned roster caches (stdlib only)."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from threading import Condition, Lock
from typing import Self
from uuid import UUID


class CommitGate:
    """Writer-preferring shared/exclusive host commit gate.

    Strict lock hierarchy:
    - Rank 1: `CommitGate` — exclusive (`with gate:`) for `host.db` / host-wide writes and test
      barriers; shared (`with gate.shared():`) for per-agent `agent.db` transactions.
    - Rank 2: `AgentLocks` — per-agent mutex serializing every read/write/pause of one Agent.

    Callers holding Rank 2 without Rank 1 (such as `pause(agent)`) never acquire Rank 1, so
    deadlock between `CommitGate` and `AgentLocks` is impossible by construction.
    """

    def __init__(self) -> None:
        self._cond = Condition(Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def __enter__(self) -> Self:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    _ = self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        return self

    def __exit__(self, *_exc: object) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()

    @contextmanager
    def shared(self) -> Generator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                _ = self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()


def shared_commit_gate(gate: AbstractContextManager[object]) -> AbstractContextManager[object]:
    """Use shared mode when `gate` is a `CommitGate`; fall back to exclusive for test locks."""
    return gate.shared() if isinstance(gate, CommitGate) else gate


class _AgentLockEntry:
    __slots__ = ("lock", "waiters")

    def __init__(self) -> None:
        self.lock = Lock()
        self.waiters = 0


class AgentLocks:
    """Per-agent mutex table with deterministic refcounted eviction (zero idle-agent growth)."""

    def __init__(self) -> None:
        self._guard = Lock()
        self._entries: dict[UUID, _AgentLockEntry] = {}

    @contextmanager
    def hold(self, agent: UUID) -> Generator[None]:
        with self._guard:
            entry = self._entries.get(agent)
            if entry is None:
                entry = _AgentLockEntry()
                self._entries[agent] = entry
            entry.waiters += 1
        acquired = False
        try:
            _ = entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            with self._guard:
                entry.waiters -= 1
                if entry.waiters == 0:
                    del self._entries[agent]


@dataclass(frozen=True, slots=True)
class CachedRosterRow[Row]:
    version: int
    row: Row | None


class VersionedValue[Value]:
    """One value cached until `Changes.version(database)` differs."""

    def __init__(self) -> None:
        self._version: int | None = None
        self._value: Value | None = None
        self._lock = Lock()

    def get(self, version: int) -> Value | None:
        with self._lock:
            return self._value if self._version == version else None

    def put(self, version: int, value: Value) -> None:
        with self._lock:
            if self._version is None or version >= self._version:
                self._version = version
                self._value = value


# meiva:note
# A roster reader's memory of each agent.db, good until the Host hears a commit to that database
# (`Changes.version`). Asking the files instead takes two calls per Agent, and beside a thread that
# parses a long record each call waits for the interpreter lock again: a list of a thousand
# unchanged Agents then took over four seconds. The version is taken before the read, so a write
# racing the read costs one more read, never a stale row. What another process writes to an agent.db
# is not heard: it shows after the Host's own next commit to that database, or a restart.
class RosterCache[Row]:
    def __init__(self) -> None:
        self._rows: dict[UUID, CachedRosterRow[Row]] = {}
        self._lock = Lock()

    def get(self, agent: UUID, version: int) -> CachedRosterRow[Row] | None:
        with self._lock:
            hit = self._rows.get(agent)
        return hit if hit is not None and hit.version == version else None

    def get_many(
        self, agents: Sequence[UUID], versions: Sequence[int | None]
    ) -> dict[UUID, CachedRosterRow[Row]]:
        with self._lock:
            return {
                agent: hit
                for agent, version in zip(agents, versions, strict=True)
                if version is not None
                and (hit := self._rows.get(agent)) is not None
                and hit.version == version
            }

    def put(self, agent: UUID, version: int, row: Row | None) -> None:
        with self._lock:
            self._rows[agent] = CachedRosterRow(version, row)

    def put_many(self, updates: Sequence[tuple[UUID, int, Row | None]]) -> None:
        if not updates:
            return
        with self._lock:
            for agent, version, row in updates:
                self._rows[agent] = CachedRosterRow(version, row)
