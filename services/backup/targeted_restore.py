# meiva:link services/backup/scheduler/docs/scheduled-workers.md

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig, select_throwaway_base
from base.cluster.dataplane.pg_tools import pg_tool
from base.db import connect_url
from base.db.rows import count_one
from base.paths.scratch import SYSTEM_SCRATCH
from services.backup.artifact import passphrase
from services.backup.dump import DUMP_TIMEOUT_S
from services.backup.dump_plan import decrypt_argv
from services.backup.layout import BackupTree
from services.backup.pipeline import (
    PipeStage,
    is_openssl_pipe_close,
    low_priority_command,
    pg_restore_argv,
    run_pipe,
)
from services.backup.restore_drill import drill_database

_CATALOGS = ("agents", "deployment_state")
_CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
_STREAM = Path(__file__).with_name("targeted_stream.py")


def _check_listing(toc: Path) -> None:
    tables: set[str] = set()
    for line in toc.read_text().splitlines():
        fields = line.partition("; ")[2].split()
        if fields[2:5] == ["TABLE", "DATA", "public"] and len(fields) > 5:
            tables.add(fields[5])
    missing = {*_CATALOGS, *_CHECKPOINT_TABLES} - tables
    if missing:
        raise RuntimeError(
            f"backup TOC is missing table data entries: {', '.join(sorted(missing))}"
        )


def _restore_pass(
    decrypt: PipeStage, argv: list[str], *, env: Mapping[str, str], listing: bool
) -> None:
    result = run_pipe(decrypt, PipeStage(low_priority_command(argv), env), timeout_s=DUMP_TIMEOUT_S)
    listing_closed = listing and is_openssl_pipe_close(
        result.upstream_returncode, result.upstream_stderr
    )
    if result.downstream_returncode != 0 or (
        result.upstream_returncode != 0 and not listing_closed
    ):
        diagnostics = (result.upstream_stderr + result.downstream_stderr).decode(errors="replace")
        raise RuntimeError(f"targeted restore failed: {diagnostics[-1000:].strip()}")


def run_targeted_drill(
    artifact: Path,
    *,
    tree: BackupTree,
    throwaway: ThrowawayConfig,
    scratch_root: Path,
    env: Mapping[str, str],
    read_limit_bps: int,
    python: str,
) -> dict[str, int]:
    restore = str(pg_tool("pg_restore", home=tree.home))
    with SYSTEM_SCRATCH.make(prefix="meiva-restore-drill-", parent=scratch_root) as scratch:
        key = passphrase.write_key_file(scratch, tree.home)
        decrypt = PipeStage(
            low_priority_command(
                [
                    python,
                    "-I",
                    str(_STREAM),
                    "feed",
                    str(artifact),
                    str(read_limit_bps),
                    *decrypt_argv(key, None),
                ]
            ),
            env,
        )
        toc = scratch / "toc"
        _restore_pass(decrypt, [restore, "--list", "--file", str(toc)], env=env, listing=True)
        _check_listing(toc)
        base = select_throwaway_base(override=throwaway.override, environ=throwaway.environ)
        with drill_database(throwaway, base, foreground=True) as url:
            argv = [
                *pg_restore_argv(restore, url),
                "--strict-names",
                "--schema=public",
                *(f"--table={table}" for table in _CATALOGS),
            ]
            _restore_pass(
                decrypt, [python, "-I", str(_STREAM), "restore", *argv], env=env, listing=False
            )
            with connect_url(url, autocommit=True, unbounded=True) as conn:
                return {
                    "agents": count_one(conn, "SELECT count(*) AS n FROM public.agents"),
                    "deployment_state": count_one(
                        conn, "SELECT count(*) AS n FROM public.deployment_state"
                    ),
                }
