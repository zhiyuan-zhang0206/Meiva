from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import assert_never

import httpx
import numpy as np

from base.agents.prompt.memory_chunking import chunk_rows
from base.api_contracts.memory_search import clean_memory_path
from base.clock import SYSTEM_TIMERS, Timers
from base.daemon.endpoints import ServiceEndpoint
from base.daemon.health import Liveness, start_health_server, stop_health_server
from base.daemon.pidfile import acquire_pidfile, pidfile_holds_daemon, remove_pidfile
from base.daemon.shutdown import run_until_shutdown
from base.embeddings.vectors import EmbeddingAPIError, EmbeddingProvider, row_vectors
from base.host.exit_codes import hard_exit as _hard_exit
from base.log import prepare_process_logging
from base.log.process import start_process_logging
from base.native_process.loaded_commit import LoadedCommit
from base.paths import meiva_home
from meiva.support.indexer_launch import ExplicitLaunch, MemoryIndexerInputs, parse_explicit_launch
from meiva_harness.derived.memory_indexer import config as indexer_config
from meiva_harness.derived.memory_indexer.backends.base import MemorySearchBackend, content_hash
from meiva_harness.derived.memory_indexer.backends.numpy import NumPyBackend
from meiva_harness.derived.memory_indexer.config import MemoryIndexerConfig
from meiva_harness.derived.memory_indexer.embeddings.factory import get_provider
from meiva_harness.derived.memory_indexer.patrol_plan import next_patrol
from meiva_harness.derived.memory_indexer.patrol_status import PatrolStatus, emit_patrol_event
from meiva_harness.lm.providers.registry import build_model_catalog

_log = logging.getLogger("meiva_harness.derived.memory_indexer.daemon")


_MD_SUFFIX = ".md"


def is_indexable(path: Path, *, config: MemoryIndexerConfig) -> bool:
    return path.suffix == _MD_SUFFIX and path.name not in config.excluded_basenames


def scan_disk(root: Path, *, config: MemoryIndexerConfig) -> dict[Path, str]:
    if not root.exists():
        return {}
    result: dict[Path, str] = {}
    for p in root.rglob(f"*{_MD_SUFFIX}"):
        if not p.is_file() or p.is_symlink() or not is_indexable(p, config=config):
            continue
        try:
            result[p.resolve()] = content_hash(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            _log.warning("[indexer] skip %s: %r", p, exc)
    return result


def _is_stale(
    record: tuple[float, str, str] | None, hash_: str, provider: EmbeddingProvider
) -> bool:
    return record is None or record[1] != hash_ or record[2] != provider.fingerprint


def vault_rel_path(path: Path, root: Path) -> str:
    """Return the canonical vault-relative POSIX key for `path`, or raise if it escapes `root`."""
    resolved_root = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise ValueError(f"memory path escapes vault root: {path}")
    return clean_memory_path(resolved.relative_to(resolved_root).as_posix())


def _index_key(path: Path, root: Path) -> str | None:
    resolved_root = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root):
        return None
    try:
        return clean_memory_path(resolved.relative_to(resolved_root).as_posix())
    except ValueError:
        return None


def dirty_paths(
    disk: dict[Path, str],
    indexed: dict[str, tuple[float, str, str]],
    provider: EmbeddingProvider,
    *,
    root: Path,
) -> set[Path]:
    resolved_root = root.resolve()
    disk_keys: dict[str, Path] = {}
    dirty: set[Path] = set()
    for path, hash_ in disk.items():
        rel = vault_rel_path(path, resolved_root)
        disk_keys[rel] = path
        if _is_stale(indexed.get(rel), hash_, provider):
            dirty.add(path)
    for key in set(indexed) - set(disk_keys):
        if key.startswith("/"):
            dirty.add(Path(key))
        else:
            dirty.add((resolved_root / key).resolve())
    return dirty


def _claim_pidfile(endpoint: ServiceEndpoint) -> None:
    if not acquire_pidfile(
        endpoint.pidfile, "meiva_harness.derived.memory_indexer.daemon", pid=os.getpid()
    ):
        _log.info(
            "[memory_indexer] daemon already running (pidfile=%s), exiting",
            endpoint.pidfile,
        )
        sys.exit(1)


def _endpoint_running(endpoint: ServiceEndpoint) -> bool:
    """Whether a daemon is already running (via its pidfile).

    Pid-reuse-safe: a live pid whose argv does not name this daemon's module
    is a recycled pid, not a running instance (audit round 2, P1)."""
    return pidfile_holds_daemon(endpoint.pidfile, "meiva_harness.derived.memory_indexer.daemon")


@dataclass
class _EmbedProgress:
    """Rows embedded so far and the vault-relative files whose rows are all embedded."""

    embedded_files: list[str]
    upsert_rows: list[tuple[str, float, str, np.ndarray, str, int]] = field(
        default_factory=list[tuple[str, float, str, np.ndarray, str, int]]
    )
    done_by_file: dict[str, int] = field(default_factory=dict[str, int])


def _classify_dirty(
    backend: MemorySearchBackend,
    paths: set[Path],
    provider: EmbeddingProvider,
    root: Path,
    *,
    config: MemoryIndexerConfig,
) -> tuple[list[str], list[tuple[str, float, str, str]]]:
    resolved_root = root.resolve()
    to_delete: list[str] = []
    to_embed: list[tuple[str, float, str, str]] = []
    existing_meta = backend.all_meta()
    for p in paths:
        rel = _index_key(p, resolved_root)
        if rel is None:
            _log.warning("[indexer] ignoring path outside vault root: %s", p)
            continue
        if (
            not is_indexable(p, config=config)
            or not p.exists()
            or not p.is_file()
            or p.is_symlink()
        ):
            to_delete.append(rel)
            continue
        try:
            content = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            _log.warning("[indexer] skip %s: %r", p, exc)
            continue
        mtime = p.stat().st_mtime
        hash_ = content_hash(content)
        prev = existing_meta.get(rel)
        if prev is not None and prev[1] == hash_ and prev[2] == provider.fingerprint:
            continue  # content unchanged AND same provider space; mtime touch only
        to_embed.append((rel, mtime, hash_, content))
    return to_delete, to_embed


def _embed_batches(
    provider: EmbeddingProvider,
    flat_rows: list[tuple[str, float, str, str, int, str]],
    total_by_file: dict[str, int],
    progress: _EmbedProgress,
    liveness: Liveness,
    *,
    config: MemoryIndexerConfig,
) -> None:
    """Embed `flat_rows` in batches, recording each embedded row (and each completed file)."""
    for i in range(0, len(flat_rows), config.batch_size):
        batch = flat_rows[i : i + config.batch_size]
        texts = [text for *_, text in batch]
        # One external call per gap; commit calls beat separately below.
        liveness.beat()
        vectors = provider.embed_batch(texts)
        for (rel, mtime, hash_, kind, chunk_idx, _), vector in zip(
            batch, row_vectors(vectors), strict=True
        ):
            progress.upsert_rows.append((rel, mtime, hash_, vector, kind, chunk_idx))
            done = progress.done_by_file.get(rel, 0) + 1
            progress.done_by_file[rel] = done
            if done == total_by_file[rel] and rel not in progress.embedded_files:
                progress.embedded_files.append(rel)


def process_paths(
    backend: MemorySearchBackend,
    paths: set[Path],
    provider: EmbeddingProvider,
    liveness: Liveness,
    *,
    root: Path,
    config: MemoryIndexerConfig,
) -> None:
    liveness.beat()
    to_delete, to_embed = _classify_dirty(backend, paths, provider, root, config=config)

    for rel in to_delete:
        liveness.beat()
        backend.delete(rel)
        _log.info("[indexer] deleted %s", rel)

    # Flatten each dirty file into its chunk rows (desc + body chunks), one
    # file at a time so per-file completeness stays visible. A file whose
    # content hash is unchanged is skipped before this point, so a re-embed
    # only happens when the file actually changed.
    rendered: list[tuple[str, list[tuple[float, str, str, int, str]]]] = []
    for path, mtime, hash_, content in sorted(to_embed, key=lambda t: t[0]):
        rows = [
            (mtime, hash_, kind, chunk_idx, text) for kind, chunk_idx, text in chunk_rows(content)
        ]
        rendered.append((path, rows))

    total_by_file = {path: len(rows) for path, rows in rendered}
    progress = _EmbedProgress(
        # A file that produces no rows (empty body, no description) is complete
        # by definition — committing it means deleting every row it used to have.
        embedded_files=[path for path, total in total_by_file.items() if total == 0]
    )
    flat_rows = [
        (path, mtime, hash_, kind, chunk_idx, text)
        for path, rows in rendered
        for mtime, hash_, kind, chunk_idx, text in rows
    ]
    try:
        _embed_batches(provider, flat_rows, total_by_file, progress, liveness, config=config)
    except EmbeddingAPIError:
        # Only files whose rows are ALL embedded commit; a partially-embedded
        # file keeps its old rows intact (consistent old state, re-embeds on
        # the next trigger against its still-mismatching hash).
        committed = _commit_files(
            backend, progress.upsert_rows, progress.embedded_files, rendered, liveness
        )
        for path in committed:
            _log.info("[indexer] indexed %s", path)
        raise

    committed = _commit_files(
        backend, progress.upsert_rows, progress.embedded_files, rendered, liveness
    )
    for path in committed:
        _log.info("[indexer] indexed %s", path)


def _commit_files(
    backend: MemorySearchBackend,
    upsert_rows: list[tuple[str, float, str, np.ndarray, str, int]],
    embedded_files: list[str],
    rendered: list[tuple[str, list[tuple[float, str, str, int, str]]]],
    liveness: Liveness,
) -> list[str]:
    if not embedded_files:
        return []
    embedded = set(embedded_files)
    committed_rows = [row for row in upsert_rows if row[0] in embedded]
    limits_by_file = {rel: _kind_limits(rows) for rel, rows in rendered if rel in embedded}
    liveness.beat()
    backend.delete_stale_rows([(rel, limits_by_file[rel]) for rel in embedded_files])
    liveness.beat()
    backend.upsert_many(committed_rows)
    return list(embedded_files)


def _kind_limits(rows: list[tuple[float, str, str, int, str]]) -> dict[str, int]:
    """kind -> how many rows the current file produces of that kind (the row
    counts are contiguous from 0, so the count doubles as the keep limit)."""
    limits: dict[str, int] = {}
    for row in rows:
        kind = row[2]
        limits[kind] = limits.get(kind, 0) + 1
    return limits


def reconcile(
    backend: MemorySearchBackend,
    provider: EmbeddingProvider,
    liveness: Liveness,
    *,
    config: MemoryIndexerConfig,
    status: PatrolStatus,
    root: Path,
) -> bool:
    started = time.monotonic()
    disk = scan_disk(root, config=config)
    scanned_at = time.monotonic()
    indexed = backend.all_meta()
    if not disk and indexed:
        status.begin(len(indexed))
        _log.error(
            "[indexer] patrol scanned no file under %s while the index holds %d path(s); "
            "refusing to prune and retrying — a vanished root must not empty the index",
            root,
            len(indexed),
        )
        return False
    dirty = dirty_paths(disk, indexed, provider, root=root)
    compared_at = time.monotonic()
    status.begin(len(dirty))

    complete = True
    if dirty:
        _log.info("[indexer] patrol: %d dirty path(s)", len(dirty))
        # Sorted for a deterministic chunk order; boundaries fall between
        # paths, and a path is one whole file, so no file is ever split
        # across chunks (`process_paths` commits a file's rows as one unit).
        ordered = sorted(dirty, key=str)
        try:
            for i in range(0, len(ordered), config.reconcile_chunk_paths):
                chunk = set(ordered[i : i + config.reconcile_chunk_paths])
                liveness.beat()  # per chunk: a rebuild outlives the liveness ceiling
                process_paths(backend, chunk, provider, liveness, root=root, config=config)
                status.settled(len(chunk))
                liveness.beat()  # chunk committed -> the rebuild is progressing
        except EmbeddingAPIError as exc:
            complete = False
            _log.error(
                "[indexer] patrol embed failed: %r — %d path(s) still behind; the next pass retries",
                exc,
                status.pending,
            )

    finished = time.monotonic()
    _log.info(
        "[indexer] patrol pass: %d file(s) scanned, %d stale; %.2fs scan / %.2fs compare / "
        "%.2fs embed (%.2fs total)",
        len(disk),
        len(dirty),
        scanned_at - started,
        compared_at - scanned_at,
        finished - compared_at,
        finished - started,
    )
    if finished - started > config.patrol_interval_s:
        _log.warning(
            "[indexer] patrol pass took %.0fs — longer than the %.0fs patrol interval",
            finished - started,
            config.patrol_interval_s,
        )
    return complete


async def _patrol_once(
    backend: MemorySearchBackend,
    provider: EmbeddingProvider,
    liveness: Liveness,
    *,
    config: MemoryIndexerConfig,
    status: PatrolStatus,
    root: Path,
) -> bool:
    try:
        return await asyncio.to_thread(
            reconcile,
            backend,
            provider,
            liveness,
            config=config,
            status=status,
            root=root,
        )
    except Exception:
        _log.exception("[indexer] patrol pass failed")
        return False


async def patrol_loop(
    backend: MemorySearchBackend,
    provider: EmbeddingProvider,
    liveness: Liveness,
    *,
    config: MemoryIndexerConfig,
    status: PatrolStatus,
    timers: Timers,
    root: Path,
) -> None:
    _log.info(
        "[indexer] patrol every %ss (retry %ss, limit %s)",
        config.patrol_interval_s,
        config.retry_backoff_s,
        config.retry_limit,
    )
    next_patrol_at = timers.monotonic()
    while True:
        liveness.beat()
        await timers.asleep(config.loop_interval_s)
        if timers.monotonic() < next_patrol_at:
            continue
        complete = await _patrol_once(
            backend, provider, liveness, config=config, status=status, root=root
        )
        liveness.beat()
        if complete:
            status.succeeded(at=timers.monotonic())
        else:
            status.failed()
        verdict = next_patrol(
            complete=complete,
            over_limit=status.over_limit,
            retry_backoff_s=config.retry_backoff_s,
            patrol_interval_s=config.patrol_interval_s,
        )
        match verdict.outcome:
            case "complete":
                pass
            case "over_limit":
                _log.error(
                    "[indexer] patrol over its retry limit (%d consecutive failures); "
                    "retrying at the normal cadence",
                    status.consecutive_failures,
                )
            case "retry":
                _log.warning("[indexer] patrol incomplete; retry in %.0fs", verdict.delay_s)
            case _:
                assert_never(verdict.outcome)
        next_patrol_at = timers.monotonic() + verdict.delay_s
        emit_patrol_event(status)


async def connect_backend_with_retry(
    provider: EmbeddingProvider,
    *,
    uri: str,
    timers: Timers,
    deadline_s: float = 30.0,
) -> NumPyBackend:
    """Wait for the memory-search listener and validate its embedding space."""
    backend = NumPyBackend(uri=uri, fingerprint=provider.fingerprint)
    start = timers.monotonic()
    last_exc: Exception | None = None
    while timers.monotonic() - start < deadline_s:
        try:
            await asyncio.to_thread(backend.connect)
            return backend
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"memory search at {uri} rejected its index metadata request "
                f"({exc.response.status_code}): {exc.response.text}"
            ) from exc
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            last_exc = exc
            _log.info(
                "[indexer] memory search at %s not ready (%s: %s), retry in 2s...",
                uri,
                type(exc).__name__,
                exc,
            )
            await timers.asleep(2.0)
    raise RuntimeError(
        f"memory search at {uri} unreachable after {deadline_s}s: {last_exc}; "
        "verify the memory-search service is running"
    ) from last_exc


def _close_backend(backend: NumPyBackend) -> None:
    """Close the backend at shutdown; a failure is logged so the remaining teardown still runs."""
    try:
        backend.close()
    except Exception:
        _log.warning("[indexer] backend close failed during shutdown", exc_info=True)


async def run(
    *,
    inputs: MemoryIndexerInputs,
    endpoint: ServiceEndpoint,
    home: Path,
    image: LoadedCommit,
    root: Path,
    tuning: MemoryIndexerConfig,
    now: Callable[[], datetime],
) -> None:
    endpoint.pidfile.parent.mkdir(parents=True, exist_ok=True)
    if _endpoint_running(endpoint):
        _log.info("[indexer] daemon already running (pidfile=%s), exiting", endpoint.pidfile)
        sys.exit(1)

    _claim_pidfile(endpoint)
    _log.info("[indexer] pidfile written: %s", endpoint.pidfile)

    # Fail fast before deriving liveness or binding healthz: an unknown
    # MEIVA_EMBEDDING_BACKEND must produce the clean configuration FATAL.
    try:
        catalog = build_model_catalog(home=home)
        provider = get_provider(
            inputs.embedding_name,
            catalog=catalog,
            timeout_s=inputs.embed_timeout_s,
            api_key=inputs.api_key,
            embeddinggemma_config=inputs.embeddinggemma_config,
            now=now,
        )
    except ValueError as exc:
        _log.critical("[indexer] embedding provider config invalid: %s", exc)
        sys.stderr.write(f"[memory_indexer] FATAL: {exc}\n")
        sys.exit(1)

    liveness = Liveness(indexer_config.liveness_timeout_seconds(inputs.embed_timeout_s))
    status = PatrolStatus(retry_limit=tuning.retry_limit)
    health = await start_health_server(
        "memory_indexer",
        endpoint.health_port,
        home=home,
        liveness=liveness,
        extra=status.health_fields,
        image=image,
    )
    _log.info("[indexer] healthz listening on :%s", endpoint.health_port)

    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    backend = await connect_backend_with_retry(
        provider,
        uri=inputs.search_uri,
        timers=SYSTEM_TIMERS,
    )
    _log.info("[indexer] connected to memory search at %s", inputs.search_uri)

    try:
        await patrol_loop(
            backend,
            provider,
            liveness,
            config=tuning,
            status=status,
            timers=SYSTEM_TIMERS,
            root=root,
        )
    finally:
        _close_backend(backend)
        await stop_health_server(health)
        remove_pidfile(endpoint.pidfile)
        _log.info("[indexer] daemon stopped")


def _run_to_exit(
    *,
    launch_run: Callable[[], Coroutine[object, object, None]],
    endpoint: ServiceEndpoint,
) -> int:
    code = 0
    try:
        failures = run_until_shutdown(
            "memory_indexer",
            launch_run(),
            on_interrupt=lambda: _log.info("[indexer] received interrupt, shutting down"),
        )
        if failures:
            _log.error("[indexer] async shutdown failed: %r", failures)
            code = 1
    except Exception:
        _log.exception("[indexer] daemon crashed — uncaught exception escaped run()")
        code = 1
    finally:
        remove_pidfile(endpoint.pidfile)
    return code


def _main_explicit(launch: ExplicitLaunch) -> None:
    """Explicit CLI launch: open the stderr and file log sinks, run until shutdown, then exit."""
    _ = start_process_logging("memory_indexer", home=launch.home)
    code = _run_to_exit(
        launch_run=lambda: run(
            inputs=launch.inputs,
            endpoint=launch.endpoint,
            home=launch.home,
            image=LoadedCommit.capture(),
            root=launch.memory_dir,
            tuning=MemoryIndexerConfig(),
            now=lambda: datetime.now(UTC),
        ),
        endpoint=launch.endpoint,
    )
    _hard_exit(code)


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point: every value comes from flags (defaults derive from `MEIVA_HOME`); the API keys
    come from the host credentials file named by `--credentials-file`."""
    args = sys.argv[1:] if argv is None else list(argv)
    check = args[:1] == ["--check-config"]
    if not check:
        prepare_process_logging()
    launch = parse_explicit_launch(
        args[1:] if check else args, default_home=meiva_home().resolve(), uid=os.geteuid()
    )
    if not check:
        _main_explicit(launch)


if __name__ == "__main__":
    main()
