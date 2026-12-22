from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest

from base.daemon.health import Liveness
from base.embeddings.vectors import EmbeddingAPIError
from meiva_meta_harness.derived.memory_indexer import daemon
from meiva_meta_harness.derived.memory_indexer.config import MemoryIndexerConfig
from meiva_meta_harness.derived.memory_indexer.patrol_status import PatrolStatus
from meiva_meta_harness.derived.memory_indexer.tests.fake_provider import DIM, FakeProvider
from meiva_meta_harness.derived.memory_search.tests.store_backend import StoreBackend
from tests.integration.mmh_services.test_memory_indexer import liveness_timeout
from tests.integration.mmh_services.test_memory_indexer import store_backend as store_backend
from tests.integration.mmh_services.test_memory_indexer import watched_root as watched_root


# meiva:note
# A clock the patrol loop drives: each wait advances time, runs the test's hook at that
# tick and ends the run once the stop time has passed.
class _Timers:
    def __init__(
        self,
        *,
        stop_at: float,
        status: PatrolStatus,
    ) -> None:
        self.now = 0.0
        self.passes: list[tuple[float, bool]] = []
        self.on_tick: Callable[[float], None] | None = None
        self._stop_at = stop_at
        self._status = status
        self._tick_monotonic_calls = 0

    def monotonic(self) -> float:
        self._tick_monotonic_calls += 1
        return self.now

    def sleep(self, seconds: float) -> None:
        raise AssertionError("the patrol loop must not block its thread")

    async def asleep(self, seconds: float) -> None:
        if self.now > 0.0 and self._tick_monotonic_calls >= 2:
            self.passes.append((self.now, self._status.consecutive_failures == 0))
        self._tick_monotonic_calls = 0
        self.now += seconds
        if self.on_tick is not None:
            self.on_tick(self.now)
        if self.now > self._stop_at:
            raise asyncio.CancelledError


async def _run_patrol(
    backend: StoreBackend,
    provider: FakeProvider,
    *,
    config: MemoryIndexerConfig,
    status: PatrolStatus,
    timers: _Timers,
    root: Path,
) -> None:
    with pytest.raises(asyncio.CancelledError):
        await daemon.patrol_loop(
            backend,
            provider,
            Liveness(liveness_timeout()),
            config=config,
            status=status,
            timers=timers,
            root=root,
        )


class _DownProvider(FakeProvider):
    def embed_batch(self, texts: list[str]) -> np.ndarray:
        raise EmbeddingAPIError("provider down")


class _FailsOnceProvider(FakeProvider):
    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    def embed_batch(self, texts: list[str]) -> np.ndarray:
        if self.failures:
            self.failures -= 1
            raise EmbeddingAPIError("provider hiccup")
        return super().embed_batch(texts)


async def test_a_changed_note_waits_for_the_next_patrol_without_a_file_event(
    tmp_path: Path,
    store_backend: StoreBackend,
    watched_root: Path,
) -> None:
    config = MemoryIndexerConfig(loop_interval_s=1.0, patrol_interval_s=100.0)
    note = tmp_path / "note.md"

    def on_tick(now: float) -> None:
        if now == 2.0:
            note.write_text("a note written between patrols")
        if now == 50.0:
            assert store_backend.all_meta() == {}, "no pass has run since the note arrived"

    status = PatrolStatus(retry_limit=config.retry_limit)
    timers = _Timers(stop_at=102.0, status=status)
    timers.on_tick = on_tick
    await _run_patrol(
        store_backend,
        FakeProvider(),
        config=config,
        status=status,
        timers=timers,
        root=watched_root,
    )

    assert timers.passes == [(1.0, True), (101.0, True)]
    assert list(store_backend.all_meta()) == ["note.md"]
    assert status.pending == 0


async def test_a_failed_pass_retries_with_fixed_backoff_then_marks_over_limit(
    tmp_path: Path,
    store_backend: StoreBackend,
    watched_root: Path,
) -> None:
    (tmp_path / "note.md").write_text("note")
    config = MemoryIndexerConfig(
        loop_interval_s=1.0, patrol_interval_s=900.0, retry_backoff_s=60.0, retry_limit=3
    )
    status = PatrolStatus(retry_limit=config.retry_limit)
    timers = _Timers(stop_at=1330.0, status=status)
    await _run_patrol(
        store_backend,
        _DownProvider(),
        config=config,
        status=status,
        timers=timers,
        root=watched_root,
    )

    assert timers.passes == [
        (1.0, False),
        (61.0, False),
        (121.0, False),
        (181.0, False),
        (1081.0, False),
    ]
    index = status.lag()
    assert index["pending_paths"] == 1
    assert index["consecutive_failures"] == 5
    assert index["over_limit"] is True
    assert index["last_success_at"] is None


async def test_health_lag_clears_once_a_retry_succeeds(
    tmp_path: Path,
    store_backend: StoreBackend,
    watched_root: Path,
) -> None:
    note = tmp_path / "note.md"
    note.write_text("note")
    config = MemoryIndexerConfig(
        loop_interval_s=1.0, patrol_interval_s=100.0, retry_backoff_s=60.0, retry_limit=3
    )
    status = PatrolStatus(retry_limit=config.retry_limit)
    timers = _Timers(stop_at=70.0, status=status)
    await _run_patrol(
        store_backend,
        _FailsOnceProvider(),
        config=config,
        status=status,
        timers=timers,
        root=watched_root,
    )

    assert timers.passes == [(1.0, False), (61.0, True)]
    index = status.lag()
    assert index["pending_paths"] == 0
    assert index["consecutive_failures"] == 0
    assert index["over_limit"] is False
    assert index["last_success_at"] is not None
    assert list(store_backend.all_meta()) == ["note.md"]


def test_over_limit_only_marks_and_keeps_the_lag_pending() -> None:
    status = PatrolStatus(retry_limit=2)
    status.begin(3)
    for _ in range(2):
        status.failed()
        assert status.over_limit is False
    status.failed()
    assert status.over_limit is True
    assert status.pending == 3
    status.succeeded(at=1.0)
    assert (status.over_limit, status.consecutive_failures, status.pending) == (False, 0, 0)


def test_patrol_compares_content_not_mtime(
    tmp_path: Path,
    store_backend: StoreBackend,
    watched_root: Path,
) -> None:
    note = tmp_path / "note.md"
    note.write_text("original content")
    original_mtime = note.stat().st_mtime
    daemon.process_paths(
        store_backend,
        {note.resolve()},
        FakeProvider(),
        Liveness(liveness_timeout()),
        root=watched_root,
        config=MemoryIndexerConfig(),
    )

    config = MemoryIndexerConfig()

    def stale() -> set[Path]:
        return daemon.dirty_paths(
            daemon.scan_disk(tmp_path, config=config),
            store_backend.all_meta(),
            FakeProvider(),
            root=watched_root,
        )

    os.utime(note, (original_mtime + 3600, original_mtime + 3600))
    assert stale() == set(), "an mtime-only change must not re-embed"

    note.write_text("changed content")
    os.utime(note, (original_mtime, original_mtime))
    assert stale() == {note.resolve()}, "a content change with the old mtime must re-embed"


def test_navigation_files_stay_out_of_the_index(
    tmp_path: Path,
    store_backend: StoreBackend,
    watched_root: Path,
) -> None:
    (tmp_path / "MEMORY.md").write_text("- [note](note.md) — description")
    sub = tmp_path / "sub"
    sub.mkdir()
    index_file = sub / "index.md"
    index_file.write_text("- [note](../note.md) — description")
    note = tmp_path / "note.md"
    note.write_text("note body")

    config = MemoryIndexerConfig()
    assert set(daemon.scan_disk(tmp_path, config=config)) == {note.resolve()}
    store_backend.upsert(
        "sub/index.md",
        1.0,
        "stale",
        np.zeros(DIM, dtype=np.float32),
        kind="body",
        chunk_idx=0,
    )
    dirty = daemon.dirty_paths(
        daemon.scan_disk(tmp_path, config=config),
        store_backend.all_meta(),
        FakeProvider(),
        root=watched_root,
    )
    assert index_file.resolve() in dirty, "an existing row for a navigation file is pruned"
    assert (tmp_path / "MEMORY.md").resolve() not in dirty, "the scan never offers one"
    daemon.process_paths(
        store_backend,
        {index_file.resolve()},
        FakeProvider(),
        Liveness(liveness_timeout()),
        root=watched_root,
        config=MemoryIndexerConfig(),
    )
    assert store_backend.all_meta() == {}


def test_a_vanished_root_fails_the_pass_instead_of_emptying_the_index(
    tmp_path: Path,
    store_backend: StoreBackend,
    watched_root: Path,
) -> None:
    note = tmp_path / "note.md"
    note.write_text("note")
    daemon.process_paths(
        store_backend,
        {note.resolve()},
        FakeProvider(),
        Liveness(liveness_timeout()),
        root=watched_root,
        config=MemoryIndexerConfig(),
    )
    indexed = store_backend.all_meta()
    assert list(indexed) == ["note.md"]
    status = PatrolStatus(retry_limit=3)

    complete = daemon.reconcile(
        store_backend,
        FakeProvider(),
        Liveness(liveness_timeout()),
        config=MemoryIndexerConfig(),
        status=status,
        root=tmp_path / "gone",
    )

    assert complete is False
    assert store_backend.all_meta() == indexed, "a vanished root must not prune the index"
    assert status.pending == 1
    assert status.lag()["last_success_at"] is None
