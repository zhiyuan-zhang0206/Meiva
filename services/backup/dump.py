# meiva:note
# Daily local Postgres backup, driven by the gateway scheduler daemon.
#
# One `pg_dump --format=custom` per day into `$MEIVA_HOME/backups/db/`,
# keeping the newest ``backup_keep`` dumps (``services.backup_keep``, default 7).
# `services.backup.scheduler.daemon` asks `services.backup.schedule.backup_due`
# independently of watchdog rounds: at the first wake after ``backup_hour`` cluster
# time with no dump for the current cluster day, so a host that was down at 03:00
# catches up. Its operation worker runs `run_backup(staging=...)` inside private
# controls; the controller links that artifact into the backup directory after the
# worker's group closed (`services.backup.scheduler.worker`).
#
# Backup cadence follows the configured cluster timezone; artifact names carry
# UTC timestamps. Retention orders those timestamps independently of host DST.
#
# Local dumps guard against bad migrations / accidental deletes / DB
# corruption. `run_backup` streams `pg_dump | openssl enc` directly into an
# encrypted partial, then renames and prunes; no plaintext dump file ever
# touches disk, and the dump never leaves this machine (see
# `docs/decisions/data/database/2026-11-12-no-offsite-postgres-backup.md`).
# The dump uses PostgreSQL's compressed custom format.
#
# The LangGraph checkpoint tables (`checkpoint_blobs`, `checkpoints`, and
# `checkpoint_writes`) are the only copy of conversation history: messages, tool
# outputs, and compaction segments all live there. Every daily dump includes them.
# The custom dump is encrypted on the fly before publication, so the local artifact
# contains the complete recoverable database without storing plaintext conversation
# data at rest.
#
# Only files matching `services.backup.artifact.names` are managed (counted
# for due-ness, pruned); a hand-made dump parked in the same directory is never
# touched.
#
# Restore procedure: `.agents/skills/meiva-guide/operations/references/db-restore.md`.

from __future__ import annotations

import logging
import signal
import subprocess
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from base.cluster.dataplane.pg_admin import local_owner_authority
from base.cluster.dataplane.pg_tools import has_pg_tool as has_pg_tool
from base.cluster.dataplane.pg_tools import pg_tool
from base.db import Database, connect_url
from base.db.rows import query_one
from base.host.private_storage import ensure_private_file
from base.native_process.os_platform import LockTimeoutError, file_lock
from base.paths.private_dir import ensure_private_dir
from services.backup.artifact import passphrase as backup_passphrase
from services.backup.artifact.intermediates import sweep_closed_partials
from services.backup.artifact.names import DUMP_NAME_RE, stamp_utc
from services.backup.dump_lines import size_breakdown
from services.backup.dump_plan import (
    DumpFiles,
    decrypt_argv,
    encrypt_argv,
    pg_dump_argv,
    pg_dump_env,
    prune_victims,
    target_files,
)
from services.backup.layout import BackupTree
from services.backup.pipeline import PipeProgress, PipeStage, low_priority_command, run_pipe

_log = logging.getLogger(__name__)

# Headroom against a stall, not an expected runtime: a full dump with
# checkpoint history takes about 6.3 min.
DUMP_TIMEOUT_S = 60 * 60
# Heartbeat cadence while a dump or an encryption runs with a progress sink
# attached. Either may run for many minutes without writing anything; a beat
# every 60 s keeps the sink's operator's view alive instead of reading a healthy
# dump as a hung one.
PROGRESS_INTERVAL_S = 60.0
# Bound the composition-sample connection (a dead DB must stall the backup log
# line only this long before degrading to "unavailable", never hang it).
_BREAKDOWN_CONNECT_TIMEOUT_S = 10
_backup_lock_guard = threading.RLock()
_backup_lock_state = threading.local()


@contextmanager
def backup_lock(tree: BackupTree, *, timeout_s: float | None = None) -> Generator[None]:
    """Serialize backup creation and verification across local processes.

    The lock is re-entrant within one thread, so a caller holding it can call
    `run_backup`.
    """
    with _backup_lock_guard:
        depth = getattr(_backup_lock_state, "depth", 0)
        if depth:
            _backup_lock_state.depth = depth + 1
            try:
                yield
            finally:
                _backup_lock_state.depth -= 1
            return

        with file_lock(tree.lock, timeout_s=timeout_s):
            _backup_lock_state.depth = 1
            try:
                yield
            finally:
                del _backup_lock_state.depth


def managed_dumps(directory: Path) -> list[tuple[datetime, Path]]:
    """This module's dumps in `directory`, oldest first, keyed by UTC instant."""
    dumps: list[tuple[datetime, Path]] = []
    if not directory.exists():
        return dumps
    for path in directory.iterdir():
        m = DUMP_NAME_RE.match(path.name)
        if m and path.is_file():
            dumps.append((stamp_utc(m["ts"]), path))
    return sorted(dumps)


# meiva:note
# The UTC instant of the newest managed dump in `directory`, or None when there is none.
def newest_dump_instant(directory: Path) -> datetime | None:
    dumps = managed_dumps(directory)
    return dumps[-1][0] if dumps else None


# meiva:note
# Delete managed dumps beyond retention: all but the newest `keep`.
def prune(directory: Path, *, keep: int) -> list[Path]:
    removed = prune_victims(managed_dumps(directory), keep)
    for path in removed:
        path.unlink()
    return removed


# meiva:note
# The dial `pg_dump` reads this cluster's whole database through.
#
# A locally owned plane dumps as the administrator acting as the schema owner
# over the home's owner-only socket (`base.cluster.dataplane.pg_admin`): password-free,
# custody-checked against this home's postmaster, and independent of the
# write generation, so a dump never needs, and never dies with, a delivered
# login. A remote-managed plane's provider URL
# (`Database.direct_url`) is its only authority; `passwordless_conninfo` keeps its
# password off argv. Both bypass PgBouncer: pg_dump holds one snapshot across
# many statements, which a transaction pooler cannot keep.
def dump_source(db: Database, *, is_remote: bool, plane_url: str, home: Path) -> str:
    if is_remote:
        return db.direct_url()
    return local_owner_authority(plane_url, remote_plane=False, home=home).verified_conninfo()


# meiva:note
# Return pg_dump conninfo and password separately so the latter never enters argv.
def passwordless_conninfo(db_url: str) -> tuple[str, str]:
    parsed = conninfo_to_dict(db_url)
    # meiva:note
    # Preserve SSL and other connection settings.  Password is the sole field
    # deliberately split into the child-only environment below.
    fields = {key: str(value) for key, value in parsed.items() if key != "password"}
    conninfo = make_conninfo(**fields)
    password = parsed.get("password")
    return conninfo, password if isinstance(password, str) else ""


def decrypt_artifact(
    artifact: Path, custom_dump: Path, *, tree: BackupTree, env: Mapping[str, str]
) -> None:
    """Decrypt one managed artifact into its raw `pg_dump --format=custom` archive.

    The caller owns `custom_dump` and removes it once consumed. The pinned
    passphrase decrypts, never placed on argv.
    """
    custom_dump.touch(mode=0o600, exist_ok=False)
    custom_dump.chmod(0o600)
    key_file = backup_passphrase.write_key_file(custom_dump.parent, tree.home)
    try:
        proc = subprocess.run(  # noqa: S603
            low_priority_command(decrypt_argv(key_file, artifact, custom_dump)),
            capture_output=True,
            check=False,
            env=env,
            timeout=DUMP_TIMEOUT_S,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"backup decrypt exited {proc.returncode}")
    finally:
        with suppress(OSError):
            key_file.unlink(missing_ok=True)


# A one-line progress report, called at most every `PROGRESS_INTERVAL_S` while the
# streamed dump+encryption pipeline runs (see `services.backup.pipeline.run_pipe`).
_ProgressSink = Callable[[str], None]


# meiva:note
# Dump the cluster DB into the managed pool and prune; return the dump path.
#
# The encrypted intermediate uses a `.partial` name (no plaintext dump file
# touches disk); only the encrypted custom-format artifact is published after
# the streamed `pg_dump | openssl enc` pipeline succeeds. A failed run removes
# its partial once both children are reaped.
# `staging` writes into a scheduled operation's private controls instead
# and leaves publication and pruning to that operation's controller.
#
# `timeout_s` lets bounded callers use a tighter ceiling than the daily
# backup default.
#
# `progress` narrates the streamed `pg_dump | openssl enc` pipeline while it
# runs — see `services.backup.pipeline.run_pipe`.
def run_backup(
    now: datetime,
    *,
    tree: BackupTree,
    db_url: str,
    keep: int,
    staging: Path | None = None,
    timeout_s: float = DUMP_TIMEOUT_S,
    progress: _ProgressSink | None = None,
    progress_interval_s: float = PROGRESS_INTERVAL_S,
    env: Mapping[str, str],
) -> Path:
    with backup_lock(tree):
        directory = tree.managed if staging is None else staging
        # Every run, the scheduled worker's staged one included, first clears
        # the backup directory of intermediates whose writers closed: a killed
        # in-process snapshot's plaintext never waits for another snapshot.
        for swept in dict.fromkeys((tree.managed, directory)):
            sweep_closed_partials(ensure_private_dir(swept))
        target = run_locked_backup(
            now,
            tree=tree,
            db_url=db_url,
            directory=directory,
            bound=_Bound(timeout_s, progress, progress_interval_s),
            env=env,
        )
        if staging is None:
            _log_written(target, prune(target.parent, keep=keep))
        return target


def prune_after_publish(target: Path, *, tree: BackupTree, keep: int) -> None:
    """Prune around a newly linked scheduled dump without waiting on the lock.

    Linking never replaces a managed name, so it needs no lock; pruning does.
    A busy lock defers pruning to the next backup instead of stalling the
    scheduler.
    """
    try:
        with backup_lock(tree, timeout_s=0):
            removed = prune(target.parent, keep=keep)
    except LockTimeoutError:
        _log.info("[backup] prune deferred while another backup owns the lock")
        removed = []
    _log_written(target, removed)


# meiva:note
# One-line DB composition for the backup log: total, the LangGraph
# checkpoint tables, and everything else.
#
# The checkpoint tables dominate DB size and dump time, so each artifact
# carries its own growth baseline. Best-effort: a failure (e.g. a fresh
# cluster missing the tables) degrades to "unavailable" and never fails the
# backup. `db_url` is the same database the dump reads.
@dataclass(frozen=True)
class _Sizes:
    total: int
    blobs: int
    checkpoints: int
    writes: int


def db_size_breakdown(db_url: str) -> str:
    try:
        with connect_url(
            db_url, autocommit=True, connect_timeout=_BREAKDOWN_CONNECT_TIMEOUT_S
        ) as conn:
            row = query_one(
                conn,
                _Sizes,
                """
                SELECT pg_database_size(current_database()) AS total,
                       COALESCE(pg_total_relation_size(to_regclass('public.checkpoint_blobs')), 0)
                           AS blobs,
                       COALESCE(pg_total_relation_size(to_regclass('public.checkpoints')), 0)
                           AS checkpoints,
                       COALESCE(pg_total_relation_size(to_regclass('public.checkpoint_writes')), 0)
                           AS writes
                """,
            )
    except psycopg.Error:
        _log.warning("[backup] db size breakdown unavailable", exc_info=True)
        return "unavailable"
    assert row is not None  # noqa: S101 — aggregate over fixed tables always returns one row
    return size_breakdown(row.total, row.blobs, row.checkpoints, row.writes)


def _log_written(target: Path, removed: list[Path]) -> None:
    _log.info(
        "[backup] wrote %s (%.1f MiB), pruned %d",
        target,
        target.stat().st_size / 2**20,
        len(removed),
    )


# meiva:note
# How each pipeline stage is bounded and narrated.
@dataclass(frozen=True)
class _Bound:
    timeout_s: float
    progress: _ProgressSink | None
    interval_s: float


# meiva:note
# Write one managed dump while `backup_lock` is held.
#
# Pipeline: `pg_dump --format=custom --compress=zstd:3` streamed over a pipe into
# AES-256-CBC encryption (`openssl enc`), both wrapped with idle I/O and lowest CPU
# priority. No plaintext dump ever lands on disk; `bound.timeout_s` bounds the whole
# pipeline, and the caller owns the lock.
def run_locked_backup(
    now: datetime,
    *,
    tree: BackupTree,
    db_url: str,
    directory: Path,
    bound: _Bound,
    env: Mapping[str, str],
) -> Path:
    if now.tzinfo is None:
        raise ValueError(f"backup needs a TZ-aware datetime, got naive {now!r}")
    directory = ensure_private_dir(directory)
    db_conninfo, password = passwordless_conninfo(db_url)
    dbname = str(conninfo_to_dict(db_url)["dbname"])
    _log.info("[backup] db composition: %s", db_size_breakdown(db_url))
    files = target_files(directory, dbname, now, {entry.name for entry in directory.iterdir()})
    files.encrypted_partial.touch(mode=0o600, exist_ok=False)
    try:
        _dump_and_encrypt(files, db_conninfo, password, tree, bound, env)
        files.encrypted_partial.rename(files.target)
    finally:
        # Both pipeline children are killed and reaped before control returns here,
        # so the partial has no live writer and never outlives a failed run.
        files.encrypted_partial.unlink(missing_ok=True)
    ensure_private_file(files.target)
    return files.target


def _dump_and_encrypt(
    files: DumpFiles,
    db_conninfo: str,
    password: str,
    tree: BackupTree,
    bound: _Bound,
    env: Mapping[str, str],
) -> None:
    files.encrypted_partial.chmod(0o600)
    key_file = backup_passphrase.write_key_file(files.encrypted_partial.parent, tree.home)
    progress = (
        PipeProgress(
            label="pg_dump | backup encryption",
            sink=bound.progress,
            size_path=files.encrypted_partial,
            interval_s=bound.interval_s,
        )
        if bound.progress is not None
        else None
    )
    try:
        result = run_pipe(
            PipeStage(
                argv=low_priority_command(
                    pg_dump_argv(str(pg_tool("pg_dump", home=tree.home)), db_conninfo)
                ),
                env=pg_dump_env(password),
            ),
            PipeStage(
                argv=low_priority_command(encrypt_argv(key_file, files.encrypted_partial)),
                env=env,
            ),
            timeout_s=bound.timeout_s,
            progress=progress,
        )
        if result.downstream_failed_first or (
            result.downstream_returncode != 0 and result.upstream_returncode == -signal.SIGPIPE
        ):
            raise RuntimeError(f"backup encryption exited {result.downstream_returncode}")
        if result.upstream_returncode != 0:
            raise RuntimeError(f"pg_dump exited {result.upstream_returncode}")
        if result.downstream_returncode != 0:
            raise RuntimeError(f"backup encryption exited {result.downstream_returncode}")
    finally:
        with suppress(OSError):
            key_file.unlink(missing_ok=True)
