# meiva:link services/backup/scheduler/docs/scheduled-workers.md
from __future__ import annotations

import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from base.clock import SYSTEM_TIMERS
from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig
from services.backup import dump as backup
from services.backup import targeted_restore
from services.backup.tests.support import minted_tree, scratch_database


def test_targeted_restore_reads_catalog_rows_and_rejects_truncated_ciphertext(
    tmp_path: Path, db_url: str
) -> None:
    tree = minted_tree(tmp_path / "home")
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    env = dict(os.environ)
    with scratch_database(db_url) as source_url, psycopg.connect(source_url) as source:
        _ = source.execute("CREATE TABLE agents (id bigint)")
        _ = source.execute("INSERT INTO agents VALUES (1), (2)")
        _ = source.execute("CREATE TABLE deployment_state (id int)")
        _ = source.execute("INSERT INTO deployment_state VALUES (1)")
        _ = source.execute("CREATE TABLE checkpoints (payload text)")
        _ = source.execute("CREATE TABLE checkpoint_blobs (payload text)")
        _ = source.execute("CREATE TABLE checkpoint_writes (payload text)")
        _ = source.execute("CREATE TABLE zz_unselected (payload text)")
        _ = source.execute(
            "INSERT INTO zz_unselected SELECT string_agg(md5(n::text), '') "
            "FROM generate_series(1, 90000) n"
        )
        source.commit()
        artifact = backup.run_backup(
            datetime(2026, 8, 8, 10, tzinfo=UTC),
            tree=tree,
            db_url=source_url,
            keep=7,
            env=env,
        )
    assert artifact.stat().st_size > 1 << 20
    with tempfile.TemporaryDirectory(prefix="meiva-targeted-", dir="/tmp") as base:
        throwaway = ThrowawayConfig(Path(base), home=tree.home, environ=env, timers=SYSTEM_TIMERS)
        assert targeted_restore.run_targeted_drill(
            artifact,
            tree=tree,
            throwaway=throwaway,
            scratch_root=scratch,
            env=env,
            read_limit_bps=16 << 20,
            python=sys.executable,
        ) == {"agents": 2, "deployment_state": 1}
        truncated = tmp_path / "truncated.dump.enc"
        _ = truncated.write_bytes(artifact.read_bytes()[:-1])
        with pytest.raises(RuntimeError, match="targeted restore failed"):
            _ = targeted_restore.run_targeted_drill(
                truncated,
                tree=tree,
                throwaway=throwaway,
                scratch_root=scratch,
                env=env,
                read_limit_bps=16 << 20,
                python=sys.executable,
            )
    assert not list(scratch.iterdir())
