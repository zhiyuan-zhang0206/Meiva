"""Restore one encrypted database artifact into throwaway Postgres and verify it.

The default target is the newest managed artifact in the local backup directory;
pass an explicit artifact path to exercise a different retained copy. The drill
never touches the live database. It decrypts, restores into a native
throwaway Postgres cluster, verifies the recovery-source tables and a
checkpoint reader sample, then removes every scratch file and the throwaway
cluster.
"""

from __future__ import annotations

import argparse
import dataclasses
import shutil
import sys
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from base.agents.history import checkpoint as checkpoint_reader
from base.clock import SYSTEM_TIMERS
from base.cluster.dataplane.pg_throwaway_base import (
    ThrowawayConfig,
    configured_base,
    format_bytes,
    select_throwaway_base,
)
from base.cluster.dataplane.pg_tools import has_pg_tool as has_pg_tool
from base.cluster.dataplane.pg_tools import pg_tool, throwaway_postgres
from base.config import ConfigBoot
from base.db import Database, connect_url
from base.db.code_version_gate import ProcessDbGate
from base.db.config import db_config_from_boot
from base.db.rows import count_one, query_one
from base.host.boundary.options import options
from base.host.db_authority.model import GATEWAY_GROUP, RUNNER_GROUP
from base.host.exit_codes import hard_exit
from base.log import logger
from base.native_process.child_env import inherited_process_env
from base.native_process.code_version import CodeVersion
from base.native_process.loaded_commit import LoadedCommit
from base.paths import meiva_home
from base.paths.scratch import SYSTEM_SCRATCH, ScratchSpace
from base.telemetry.delivery.state import process_name
from services.backup import dump as backup
from services.backup.artifact import passphrase as backup_passphrase
from services.backup.checkpoint_verify import (
    CENSUS_THREADS as CENSUS_THREADS,
)
from services.backup.checkpoint_verify import (
    TypeCensus as TypeCensus,
)
from services.backup.checkpoint_verify import (
    census_checkpoint_types as census_checkpoint_types,
)
from services.backup.checkpoint_verify import (
    select_sample_message_threads,
    table_exists,
)
from services.backup.dump_lines import (
    is_pg_restore_header_error,
    restore_failure_message,
    restore_header_failure_message,
)
from services.backup.dump_plan import decrypt_argv
from services.backup.layout import BackupTree
from services.backup.pipeline import (
    PipeStage,
    is_openssl_pipe_close,
    low_priority_command,
    pg_restore_argv,
    run_pipe,
)


@dataclass(frozen=True)
class RestoreReport:
    """Observed data-plane facts from one successful scratch restore."""

    agents: int
    checkpoint_blobs: int
    checkpoints: int
    checkpoint_writes: int
    sample_agent_id: int
    sample_message_count: int
    agents_owner: str
    census: TypeCensus


@dataclass(frozen=True)
class _Owner:
    owner: str | None


# meiva:note
# The newest managed artifact of the tree's dump pool.
def newest_artifact(tree: BackupTree) -> Path:
    artifacts = backup.managed_dumps(tree.managed)
    if not artifacts:
        raise RuntimeError("no managed backup artifact exists")
    return artifacts[-1][1]


RESTORE_ROLES = ("meiva_main", GATEWAY_GROUP, RUNNER_GROUP, "grafana_ro", "zzy")
"""Roles a managed dump's OWNER/GRANT statements reference. initdb only
creates the `meiva` superuser; without these pg_restore fails on
`role "..." does not exist` (2026-08-27 prod drill finding). They are created
as plain LOGIN roles without a password (trust auth): a restore needs them
only to exist. The two write-generation capability groups
(`base.cluster.authority`) hold every application grant and default
privilege, so a dump of an always-authenticated home names both; the
generation logins own nothing and hold no direct grant, so none is needed.
`zzy` is the live admin role ad-hoc artifacts are created under (the
`model_sweep_backup_*` sweep convention); the dump re-owns such objects to it,
so the scratch cluster must carry the role too (2026-09-21 prod drill finding)."""


def _ensure_restore_roles(db_url: str) -> None:
    """Create the dump-referenced roles in the throwaway cluster, idempotently."""
    from psycopg import sql as pgsql

    with connect_url(db_url, autocommit=True, unbounded=True) as conn:
        for role in RESTORE_ROLES:
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
            if exists is None:
                conn.execute(pgsql.SQL("CREATE ROLE {} LOGIN").format(pgsql.Identifier(role)))


# meiva:note
# Stream-decrypt an encrypted artifact directly into `pg_restore` over a pipe so no
# multi-GiB plaintext dump touches disk. Both children run at idle I/O and lowest CPU
# priority; failure attribution preserves `pg_restore` capacity diagnosis when downstream
# exits mid-stream (and OpenSSL reports a closed output pipe) while never missing a bad
# passphrase or truncated ciphertext from `openssl enc -d`.
def restore_artifact(
    artifact: Path,
    db_url: str,
    *,
    scratch: Path,
    tree: BackupTree,
    base: Path,
    env: Mapping[str, str],
    timeout_s: float = backup.DUMP_TIMEOUT_S,
) -> None:
    key_file = backup_passphrase.write_key_file(scratch, tree.home)
    try:
        result = run_pipe(
            PipeStage(
                argv=low_priority_command(decrypt_argv(key_file, artifact)),
                env=env,
            ),
            PipeStage(
                argv=low_priority_command(
                    pg_restore_argv(str(pg_tool("pg_restore", home=tree.home)), db_url)
                ),
                env=env,
            ),
            timeout_s=timeout_s,
        )
    finally:
        with suppress(OSError):
            key_file.unlink(missing_ok=True)

    pipe_closed = is_openssl_pipe_close(result.upstream_returncode, result.upstream_stderr)
    if (
        result.downstream_returncode != 0
        and pipe_closed
        and is_pg_restore_header_error(result.downstream_stderr)
    ):
        raise RuntimeError(
            restore_header_failure_message(
                result.downstream_returncode,
                result.downstream_stderr,
            )
        )
    if (result.downstream_failed_first and (result.upstream_returncode == 0 or pipe_closed)) or (
        result.downstream_returncode != 0 and pipe_closed
    ):
        raise RuntimeError(
            restore_failure_message(
                result.downstream_returncode,
                result.downstream_stderr,
                base,
                format_bytes(shutil.disk_usage(base).free),
            )
        )
    if result.upstream_returncode != 0:
        detail = "\n".join(
            result.upstream_stderr.decode(errors="replace").splitlines()[-5:]
        ).strip()
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(f"backup decrypt exited {result.upstream_returncode}{suffix}")
    if result.downstream_returncode != 0:
        raise RuntimeError(
            restore_failure_message(
                result.downstream_returncode,
                result.downstream_stderr,
                base,
                format_bytes(shutil.disk_usage(base).free),
            )
        )


def verify_restored_database(
    db_url: str, *, database_for_url: Callable[[str], Database]
) -> RestoreReport:
    """Verify schema, table counts, and a readable checkpoint conversation.

    Candidate threads are selected via indexed lookups (preferring recently
    active native `meiva` agents from `agents_meta`, falling back to recent
    `agents` and a loose `checkpoints_pkey` scan when `agents_meta` has no
    matching rows). External-harness agents can occupy recent threads with an
    empty LangGraph `messages` channel, so the reader walks candidates in order
    until it decodes a non-empty conversation; any corrupted checkpoint still
    fails immediately."""

    required_tables = ("agents", "checkpoint_blobs", "checkpoints", "checkpoint_writes")
    with connect_url(db_url, autocommit=True, unbounded=True) as conn:
        for table in required_tables:
            if not table_exists(conn, table):
                raise RuntimeError(f"restored schema is missing {table}")
        agents = count_one(conn, "SELECT count(*) AS n FROM agents")
        blobs = count_one(conn, "SELECT count(*) AS n FROM checkpoint_blobs")
        checkpoints = count_one(conn, "SELECT count(*) AS n FROM checkpoints")
        writes = count_one(conn, "SELECT count(*) AS n FROM checkpoint_writes")
        sample_candidates = select_sample_message_threads(conn)
        owner = query_one(
            conn,
            _Owner,
            "SELECT pg_catalog.pg_get_userbyid(relowner) AS owner FROM pg_catalog.pg_class "
            "WHERE relname = 'agents' AND relnamespace = to_regnamespace('public')",
        )
        census = census_checkpoint_types(conn)
    if not sample_candidates:
        raise RuntimeError("restored checkpoints contain no readable agent conversation")

    restored = database_for_url(db_url)
    sample_agent_id: int | None = None
    sample_message_count = 0
    for thread_id in sample_candidates:
        candidate_id = int(thread_id)
        candidate_messages = checkpoint_reader.load_checkpoint_messages_full(restored, candidate_id)
        if candidate_messages:
            sample_agent_id = candidate_id
            sample_message_count = len(candidate_messages)
            break
    if sample_agent_id is None or sample_message_count == 0:
        raise RuntimeError("restored checkpoint conversation has no messages")

    if owner is None or not owner.owner:
        raise RuntimeError("restored agents table has no resolvable owner")
    refusal = census.failure()
    if refusal is not None:
        raise RuntimeError(f"restored checkpoints do not read back: {refusal}")

    return RestoreReport(
        agents=agents,
        checkpoint_blobs=blobs,
        checkpoints=checkpoints,
        checkpoint_writes=writes,
        sample_agent_id=sample_agent_id,
        sample_message_count=sample_message_count,
        agents_owner=owner.owner,
        census=census,
    )


_SCRATCH_SPACE_FACTOR = 3.0
"""Scratch space the drill reserves on the base holding the restored copy, as a
multiple of the artifact's size (AES-CBC adds at most 32 bytes over the plaintext
custom dump). A floor for picking the base, not a size prediction: the restore holds
the dump's content decompressed, and in-dump zstd ratios vary with content mix.
Measured on the daily drill: 2026-09-14 restored >=17 GiB from a 10.16 GiB artifact
(~1.7x); 2026-09-19 restored ~8 GiB from a ~3.0 GiB artifact (>=2.7x at 60s sampling —
it outgrew the 7.8 GiB tmpfs that 2x had cleared, task #4033). 3x keeps margin above
the observed maximum while remaining a floor. A base that clears it is not guaranteed
to fit; one that fails it is almost certainly too small."""


def scratch_space_requirement(artifact: Path) -> int:
    """Bytes the base holding this artifact's restore must offer (an estimate — see
    `_SCRATCH_SPACE_FACTOR`)."""
    return int(artifact.stat().st_size * _SCRATCH_SPACE_FACTOR)


@contextmanager
def drill_database(throwaway: ThrowawayConfig, base: Path, *, foreground: bool) -> Generator[str]:
    # meiva:link services/backup/scheduler/docs/scheduled-workers.md
    with throwaway_postgres(
        config=throwaway, base=base, foreground=foreground, command_wrapper=low_priority_command
    ) as url:
        _ensure_restore_roles(url)
        yield url


def run_drill(
    artifact: Path,
    *,
    tree: BackupTree,
    database_for_url: Callable[[str], Database],
    throwaway: ThrowawayConfig,
    foreground: bool = False,
    scratch_root: Path | None = None,
    scratch_space: ScratchSpace = SYSTEM_SCRATCH,
    env: Mapping[str, str],
) -> tuple[RestoreReport, float]:
    """Run the complete streaming decrypt, restore, and verification drill.

    `scratch_root` places the temporary key file inside a caller-owned private
    directory, so a caller that proves the drill's closure can remove it even
    when the drill was killed before its own cleanup. No plaintext dump file is
    written to disk, and the throwaway Postgres cluster (`initdb` and
    `postgres` / `pg_ctl`) runs under `low_priority_command` (`ionice -c 3 -t`
    and `nice -n 19`) even when invoked directly outside the scheduled worker.
    """
    if not artifact.is_file():
        raise RuntimeError(f"backup artifact does not exist: {artifact.name}")
    started = time.monotonic()
    required = scratch_space_requirement(artifact)
    base = select_throwaway_base(required, override=throwaway.override, environ=throwaway.environ)
    logger.info(
        f"restore drill: scratch cluster on {base} "
        f"(estimate {format_bytes(required)} for artifact {artifact.name})"
    )
    with (
        scratch_space.make(prefix="meiva-restore-drill-", parent=scratch_root) as scratch,
        drill_database(throwaway, base, foreground=foreground) as scratch_db_url,
    ):
        restore_artifact(artifact, scratch_db_url, scratch=scratch, tree=tree, base=base, env=env)
        report = verify_restored_database(scratch_db_url, database_for_url=database_for_url)
    return report, time.monotonic() - started


# meiva:note
# The command line, parsed: the artifact to restore, or None for the newest managed one.
@dataclass(frozen=True)
class _Arguments:
    artifact: Path | None


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description="Restore and verify an encrypted Meiva DB backup.")
    parser.add_argument("artifact", nargs="?", type=Path, help="managed .dump.enc artifact")
    args = options(parser.parse_args(argv), _Arguments)
    config = ConfigBoot()
    config.read_process_environment()
    home = meiva_home()
    tree = BackupTree(home)
    throwaway = ThrowawayConfig(
        configured_base(config.view.data_plane.pg_throwaway_base),
        home=home,
        environ=config.process_environment(),
        timers=SYSTEM_TIMERS,
    )
    image = LoadedCommit.capture()
    version = CodeVersion(image)
    gate = ProcessDbGate(version=version.get, process=process_name(), end_process=hard_exit)

    def database_for_url(url: str) -> Database:
        return Database(dataclasses.replace(db_config_from_boot(config), db_url=url), gate=gate)

    report, elapsed = run_drill(
        args.artifact or newest_artifact(tree),
        tree=tree,
        throwaway=throwaway,
        database_for_url=database_for_url,
        env=inherited_process_env(),
    )
    print(  # noqa: T201 — the operator command's result line, read on stdout
        "restore drill passed: "
        f"agents={report.agents} checkpoints={report.checkpoints} "
        f"checkpoint_blobs={report.checkpoint_blobs} "
        f"checkpoint_writes={report.checkpoint_writes} "
        f"sample_agent={report.sample_agent_id} messages={report.sample_message_count} "
        f"agents_owner={report.agents_owner} {report.census.summary()} "
        f"elapsed_seconds={elapsed:.1f}"
    )


if __name__ == "__main__":
    main(sys.argv[1:])
