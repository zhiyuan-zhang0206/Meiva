import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import pytest

from base.db.sqlite.schema import SchemaVersionError
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.paths import agent_workspace_path
from mmhr.agent_host.invocation.host_runtime.registry.workspace_migration import (
    WorkspaceMigration,
)
from mmhr.agent_host.lifecycle.instance import AlreadyRunningError, HeldInstanceLock
from mmhr.storage.schemas.host import HOST_DB, host_db_at

AGENT = UUID("01a2c32f-2200-70aa-b6b0-d5837c3f1a3b")


def _migration(home: Path) -> WorkspaceMigration:
    host_home = home / "host"
    user_home = home / "account"
    (host_home / "state").mkdir(parents=True)
    user_home.mkdir()
    _ = (host_home / "host.json").write_text('{"workspace_root": null}')
    operation = WorkspaceMigration(host_home, home, user_home, False)
    HOST_DB.ensure(operation.database, darwin=False, timeout_s=2)
    with HOST_DB.write(operation.database, darwin=False, timeout_s=2) as conn:
        _ = conn.execute(
            "INSERT INTO host_agent_registry VALUES (?, 'host', ?, 1)",
            (
                str(AGENT),
                json.dumps(
                    {
                        "agent": str(AGENT),
                        "activate": True,
                        "workspace": str(home / "workspaces" / "42"),
                    }
                ),
            ),
        )
        _ = conn.execute("PRAGMA user_version = 13")
    source = home / "workspaces" / "42"
    source.mkdir(parents=True)
    _ = (source / "keep.txt").write_text("workspace content")
    claude = project_record_path(user_home / ".claude", source, "some-session")
    claude.parent.mkdir(parents=True)
    _ = claude.write_text("provider transcript bytes")
    FileSessionRegistry(host_home / "state" / "harness" / "sessions").save(
        SessionRecord(AGENT.int, "session-id", str(source), "model", "created", "updated", "codex")
    )
    return operation


def test_offline_migration_repairs_paths_and_keeps_history(tmp_path: Path) -> None:
    migration = _migration(tmp_path)
    source = tmp_path / "workspaces" / "42"
    target = agent_workspace_path(tmp_path, AGENT)
    orphan = source.with_name("57")
    orphan.mkdir()
    with pytest.raises(SchemaVersionError, match="offline Agent workspace migration"):
        _ = host_db_at(tmp_path).migrate_existing(migration.database, darwin=False, timeout_s=2)
    preview = migration.preview()
    assert preview.orphans == (orphan,)
    assert source.is_dir() and not target.exists()
    assert not migration.journal.exists()
    migration.apply()
    migration.apply()
    migration.verify()
    assert not source.exists() and orphan.is_dir()
    assert (target / "keep.txt").read_text() == "workspace content"
    provider = project_record_path(tmp_path / "account" / ".claude", target, "some-session")
    assert provider.read_text() == "provider transcript bytes"
    assert (migration.host_home / "host.json").read_text().strip() == "{}"
    assert host_db_at(tmp_path).migrate_existing(migration.database, darwin=False, timeout_s=2)
    with HOST_DB.read(migration.database, timeout_s=2) as conn:
        assert conn.execute(
            "SELECT json_type(entry_json, '$.workspace') FROM host_agent_registry"
        ).fetchone() == (None,)


@pytest.mark.parametrize("rollback", [False, True])
def test_resume_or_reverse_an_interrupted_directory_move(tmp_path: Path, rollback: bool) -> None:
    migration = _migration(tmp_path)

    def interrupt(path: Path, destination: Path) -> None:
        _ = path.rename(destination)
        raise InterruptedError("simulated process loss after rename")

    with pytest.raises(InterruptedError):
        migration.apply(rename=interrupt)
    assert migration.journal.is_file()
    source = tmp_path / "workspaces" / "42"
    target = agent_workspace_path(tmp_path, AGENT)
    action: Callable[[], None] = migration.rollback if rollback else migration.apply
    action()
    action()
    at = source if rollback else target
    assert (at / "keep.txt").read_text() == "workspace content"
    assert not (target if rollback else source).exists()


@pytest.mark.parametrize("make_link", [False, True])
def test_preflight_refuses_occupied_uuid_destination(tmp_path: Path, make_link: bool) -> None:
    migration = _migration(tmp_path)
    target = agent_workspace_path(tmp_path, AGENT)
    source = tmp_path / "workspaces" / "42"
    if make_link:
        target.symlink_to(source, target_is_directory=True)
    else:
        target.mkdir()
    with pytest.raises(ValueError, match="destination"):
        migration.apply()
    assert not migration.journal.exists()
    assert (source / "keep.txt").is_file()


def test_rollback_restores_binding_and_bootstrap_exactly(tmp_path: Path) -> None:
    migration = _migration(tmp_path)
    config = migration.host_home / "host.json"
    [binding] = migration.database.parent.glob("harness/sessions/*.json")
    before = config.read_bytes(), binding.read_bytes()
    migration.apply()
    assert before != (config.read_bytes(), binding.read_bytes())
    migration.rollback()
    migration.rollback()
    assert before == (config.read_bytes(), binding.read_bytes())
    assert (tmp_path / "workspaces" / "42" / "keep.txt").is_file()


def test_active_script_with_old_workspace_blocks_apply_before_a_rename(tmp_path: Path) -> None:
    migration = _migration(tmp_path)
    source = tmp_path / "workspaces" / "42"
    with sqlite3.connect(migration.database) as conn:
        _ = conn.execute(
            "INSERT INTO schedules (name, trigger_kind, interval_seconds, timezone, action, "
            "script_text, timeout_seconds, enabled, next_fire_at, created_at, updated_at) "
            "VALUES ('fixture', 'every', 60, 'UTC', 'script', ?, 60, 1, 't', 't', 't')",
            ("pth = '~/workspaces/42/notes.txt'",),
        )
    [ref] = migration.preview().schedules
    assert ref.owner is None and ref.schedule == 1 and ref.workspaces == (source,)
    with pytest.raises(ValueError, match="Update enabled schedules"):
        migration.apply()
    assert source.is_dir() and not migration.journal.exists()


def test_unfinished_transfer_is_refused_before_writing(tmp_path: Path) -> None:
    migration = _migration(tmp_path)
    with sqlite3.connect(migration.database) as conn:
        _ = conn.execute(
            "UPDATE host_agent_registry SET entry_json = json_set(entry_json, '$.moving', json('{}'))"
        )
    with pytest.raises(ValueError, match="in-progress transfer"):
        migration.apply()
    assert not migration.journal.exists()


def test_a_live_host_or_a_noncanonical_v14_home_blocks_the_operation(tmp_path: Path) -> None:
    migration = _migration(tmp_path)
    lock = HeldInstanceLock(migration.host_home)
    try:
        with pytest.raises(AlreadyRunningError):
            migration.apply()
    finally:
        lock.close()
    assert not migration.journal.exists()
    migration.apply()
    with pytest.raises(SchemaVersionError, match="offline Agent workspace migration"):
        _ = host_db_at(tmp_path / "other").migrate_existing(
            migration.database, darwin=False, timeout_s=2
        )
