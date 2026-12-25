from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from base.api_contracts.harness import ForkThreadRequest, ForkThreadResult
from base.host.private_storage import ensure_private_dir
from meiva_harness.record_wire import database_path, fork_thread
from meiva_harness.storage.schema import MEIVA_HARNESS_DB


def _seed_source(meiva_home: Path, source_agent: object, thread_id: str) -> Path:
    from uuid import UUID

    assert isinstance(source_agent, UUID)
    db = database_path(meiva_home, source_agent)
    for directory in reversed(db.parents[:4]):
        _ = ensure_private_dir(directory)
    MEIVA_HARNESS_DB.ensure(db, darwin=sys.platform == "darwin", timeout_s=5)
    with MEIVA_HARNESS_DB.write(db, darwin=sys.platform == "darwin", timeout_s=5) as conn:
        _ = conn.execute(
            "INSERT INTO meiva_harness_checkpoints "
            "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
            "VALUES (?, '', 'cp-1', NULL, NULL, ?, ?)",
            (thread_id, json.dumps({"id": "cp-1", "v": 4}), json.dumps({"step": 0})),
        )
        _ = conn.execute(
            "INSERT INTO meiva_harness_checkpoints "
            "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
            "VALUES (?, '', 'cp-2', 'cp-1', NULL, ?, ?)",
            (thread_id, json.dumps({"id": "cp-2", "v": 4}), json.dumps({"step": 1})),
        )
        _ = conn.execute(
            "INSERT INTO meiva_harness_checkpoint_blobs "
            "(thread_id, checkpoint_ns, channel, version, type, blob) "
            "VALUES (?, '', 'messages', '1', 'json', ?)",
            (thread_id, b"[]"),
        )
        _ = conn.execute(
            "INSERT INTO meiva_harness_checkpoint_writes "
            "(thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, blob) "
            "VALUES (?, '', 'cp-2', 'task-1', '', 0, 'messages', 'json', ?)",
            (thread_id, b"[]"),
        )
        _ = conn.execute(
            "INSERT INTO consumed_inputs "
            "(input_uuid, inbox_id, input_key, claimed_at, checkpoint_id, consumed_at) "
            "VALUES (?, 1, 'k-1', '2026-12-25T00:00:00+00:00', 'cp-2', '2026-12-25T00:00:01+00:00')",
            (str(uuid4()),),
        )
    return db


def test_fork_thread_clones_checkpoints_without_mutating_source_or_consumed_inputs(
    tmp_path: Path,
) -> None:
    source_id, target_id = uuid4(), uuid4()
    src_db = _seed_source(tmp_path, source_id, "thread-src")
    request = ForkThreadRequest(
        version=3,
        type="fork_thread",
        source_agent=source_id,
        source_thread_id="thread-src",
        target_agent=target_id,
        target_thread_id=str(target_id),
        meiva_home=tmp_path,
        darwin=sys.platform == "darwin",
    )
    result = fork_thread(request)
    assert result.checkpoints == 2
    dst_db = database_path(tmp_path, target_id)
    assert dst_db.is_file()
    with MEIVA_HARNESS_DB.read(dst_db, timeout_s=5) as conn:
        cp_rows = conn.execute(
            "SELECT thread_id, checkpoint_id, parent_checkpoint_id FROM meiva_harness_checkpoints ORDER BY checkpoint_id"
        ).fetchall()
        assert cp_rows == [
            (str(target_id), "cp-1", None),
            (str(target_id), "cp-2", "cp-1"),
        ]
        assert conn.execute(
            "SELECT thread_id, channel FROM meiva_harness_checkpoint_blobs"
        ).fetchall() == [(str(target_id), "messages")]
        assert conn.execute(
            "SELECT thread_id, checkpoint_id FROM meiva_harness_checkpoint_writes"
        ).fetchall() == [(str(target_id), "cp-2")]
        assert conn.execute("SELECT count(*) FROM consumed_inputs").fetchone() == (0,)
    # Source remains untouched.
    with MEIVA_HARNESS_DB.read(src_db, timeout_s=5) as conn:
        assert conn.execute(
            "SELECT count(*) FROM meiva_harness_checkpoints WHERE thread_id = 'thread-src'"
        ).fetchone() == (2,)
        assert conn.execute("SELECT count(*) FROM consumed_inputs").fetchone() == (1,)


def test_fork_thread_cli_entrypoint_and_rejections(tmp_path: Path) -> None:
    source_id, target_id = uuid4(), uuid4()
    _ = _seed_source(tmp_path, source_id, "thread-src")
    request = ForkThreadRequest(
        version=3,
        type="fork_thread",
        source_agent=source_id,
        source_thread_id="thread-src",
        target_agent=target_id,
        target_thread_id=str(target_id),
        meiva_home=tmp_path,
        darwin=sys.platform == "darwin",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "meiva_harness.cli", "--fork"],
        input=(request.model_dump_json() + "\n").encode(),
        capture_output=True,
        check=True,
    )
    reply = ForkThreadResult.model_validate_json(proc.stdout.strip())
    reply.check_request(request)
    assert reply.checkpoints == 2

    # Second fork into same target must fail cleanly.
    with pytest.raises(ValueError, match="already exists"):
        _ = fork_thread(request)

    # Fork from missing source DB fails cleanly.
    missing = ForkThreadRequest(
        version=3,
        type="fork_thread",
        source_agent=uuid4(),
        source_thread_id="missing",
        target_agent=uuid4(),
        target_thread_id="target-missing",
        meiva_home=tmp_path,
        darwin=sys.platform == "darwin",
    )
    with pytest.raises(ValueError, match="no Meiva Harness database"):
        _ = fork_thread(missing)
