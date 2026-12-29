"""Relocate Host and Bridge workspaces offline while the registry is still on v13."""

from __future__ import annotations

import argparse
import json
import re
import stat
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

from base.db.sqlite.schema import SchemaVersionError, SqliteSchema
from base.host.atomic_io import fsync_parent, write_text_atomic
from base.host.boundary.untyped import object_sequence
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.registry import FileSessionRegistry
from base.paths import (
    agent_host_lock_path,
    agent_workspace_path,
    harness_sessions_dir,
    workspaces_path,
)
from mmhr.agent_host.invocation.host_runtime.config import (
    require_directory,
    require_external_directory,
)
from mmhr.agent_host.invocation.host_runtime.registry_store import registry_database
from mmhr.agent_host.lifecycle.instance import HeldInstanceLock
from mmhr.storage.schemas.agent import AGENT_DB
from mmhr.storage.schemas.host import WORKSPACE_PATHS_VERSION

_V13 = SqliteSchema(version=WORKSPACE_PATHS_VERSION, ddl="")
_TIMEOUT = 5.0
_JSON = TypeAdapter(dict[str, JsonValue])


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WorkspaceChange(_Entry):
    agent: UUID
    old: Path
    new: Path


class DirectoryMove(_Entry):
    source: Path
    destination: Path
    device: int
    inode: int


class FileEdit(_Entry):
    path: Path
    before: str
    after: str
    mode: int


class ScheduleReference(_Entry):
    owner: UUID | None
    schedule: int
    enabled: bool
    workspaces: tuple[Path, ...]


class MigrationPlan(_Entry):
    host_home: Path
    meiva_home: Path
    user_home: Path
    workspaces: tuple[WorkspaceChange, ...]
    directories: tuple[DirectoryMove, ...]
    files: tuple[FileEdit, ...]
    schedules: tuple[ScheduleReference, ...]
    orphans: tuple[Path, ...]


def _rename(source: Path, destination: Path) -> None:
    _ = source.rename(destination)


@dataclass(frozen=True, slots=True)
class WorkspaceMigration:
    host_home: Path
    meiva_home: Path
    user_home: Path
    darwin: bool

    @property
    def database(self) -> Path:
        return registry_database(self.host_home)

    @property
    def journal(self) -> Path:
        return self.database.with_name("workspace-migration.json")

    @contextmanager
    def _offline(self) -> Generator[None]:
        for directory in (self.host_home, self.meiva_home, self.user_home):
            if require_directory(directory) != directory:
                raise ValueError(f"Migration requires canonical homes: {directory}")
        lock_path = agent_host_lock_path(self.host_home)
        if _present(lock_path):
            _ = _require_file(lock_path)
        lock = HeldInstanceLock(self.host_home)
        try:
            _ = lock.claim_host_home()
            _require_database(self.database)
            yield
        finally:
            lock.close()

    def preview(self) -> MigrationPlan:
        with self._offline():
            return self._journal_plan() or self._new_plan()

    def apply(self, *, rename: Callable[[Path, Path], None] = _rename) -> None:
        with self._offline():
            held = self._journal_plan()
            plan = self._new_plan() if held is None else held
            blocking = [(entry.owner, entry.schedule) for entry in plan.schedules if entry.enabled]
            if blocking:
                raise ValueError(
                    f"Update enabled schedules with old workspace paths first: {blocking}"
                )
            self._check_registry(plan)
            _check_operations(plan)
            if held is None:
                write_text_atomic(
                    self.journal, plan.model_dump_json(indent=2), mode=0o600, sync_parent=True
                )
            for move in plan.directories:
                _apply_move(move, forward=True, rename=rename)
            for replacement in plan.files:
                _apply_file(replacement, forward=True)
            self._write_registry(plan, forward=True)
            self._verify(plan, forward=True)

    def rollback(self) -> None:
        with self._offline():
            plan = self._require_journal()
            self._check_registry(plan)
            _check_operations(plan)
            for replacement in reversed(plan.files):
                _apply_file(replacement, forward=False)
            for move in reversed(plan.directories):
                _apply_move(move, forward=False, rename=_rename)
            self._write_registry(plan, forward=False)
            self._verify(plan, forward=False)

    def verify(self) -> None:
        with self._offline():
            self._verify(self._require_journal(), forward=True)

    def _require_journal(self) -> MigrationPlan:
        if (plan := self._journal_plan()) is None:
            raise ValueError(f"No workspace migration journal: {self.journal}")
        return plan

    def _journal_plan(self) -> MigrationPlan | None:
        if not _present(self.journal):
            return None
        mode = _require_file(self.journal)
        if mode != 0o600 or self.journal.stat().st_uid != self.host_home.stat().st_uid:
            raise ValueError("Workspace migration journal must be private to the Host user")
        plan = MigrationPlan.model_validate_json(self.journal.read_bytes())
        if (plan.host_home, plan.meiva_home, plan.user_home) != (
            self.host_home,
            self.meiva_home,
            self.user_home,
        ):
            raise ValueError("Workspace migration journal belongs to different homes")
        return plan

    def _new_plan(self) -> MigrationPlan:
        with _V13.read(self.database, timeout_s=_TIMEOUT) as conn:
            agents, changes = _workspace_changes(conn, self)
            schedules = list(_schedule_references(conn, None, changes))
        dirs, files = _workspace_operations(self, changes)
        for agent in agents:
            database = self.database.parent / "agents" / str(agent) / "agent.db"
            if _present(database) and changes:
                _require_database(database)
                with AGENT_DB.read(database, timeout_s=_TIMEOUT) as conn:
                    schedules.extend(_schedule_references(conn, agent, changes))
        return MigrationPlan(
            host_home=self.host_home,
            meiva_home=self.meiva_home,
            user_home=self.user_home,
            workspaces=changes,
            directories=dirs,
            files=files,
            schedules=tuple(schedules),
            orphans=_orphan_directories(self.meiva_home, changes),
        )

    def _check_registry(self, plan: MigrationPlan) -> None:
        with _V13.read(self.database, timeout_s=_TIMEOUT) as conn:
            _check_registry(conn, plan)

    def _write_registry(self, plan: MigrationPlan, *, forward: bool) -> None:
        with _V13.write(self.database, darwin=self.darwin, timeout_s=_TIMEOUT) as conn:
            _check_registry(conn, plan)
            for change in plan.workspaces:
                _ = conn.execute(
                    "UPDATE host_agent_registry SET entry_json = json_set(entry_json, '$.workspace', ?) "
                    "WHERE agent_uuid = ?",
                    (str(change.new if forward else change.old), str(change.agent)),
                )

    def _verify(self, plan: MigrationPlan, *, forward: bool) -> None:
        with _V13.read(self.database, timeout_s=_TIMEOUT) as conn:
            paths = _registry_paths(conn)
            for change in plan.workspaces:
                if paths.get(change.agent) != (change.new if forward else change.old):
                    raise ValueError(f"Workspace registry has not settled for {change.agent}")
        for move in plan.directories:
            if _moved(move) != forward:
                raise ValueError(f"Directory move has not settled at {move.destination}")
        for edit in plan.files:
            if _read_file(edit.path) != (edit.after if forward else edit.before):
                raise ValueError(f"Workspace reference has not settled in {edit.path}")


def _registry_paths(conn: Connection) -> dict[UUID, Path]:
    rows = conn.execute(
        "SELECT agent_uuid, runner, json_extract(entry_json, '$.workspace'), "
        "json_extract(entry_json, '$.moving') FROM host_agent_registry ORDER BY position"
    )
    paths: dict[UUID, Path] = {}
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as agent, str(), str() | None, str()):
                raise ValueError(f"Finish or cancel the in-progress transfer for Agent {agent}")
            case (str(), "cloud", str() | None, None):
                continue
            case (str() as agent, "host" | "bridge", str() as workspace, None):
                paths[UUID(agent)] = Path(workspace)
            case _:
                raise ValueError("Host registry has a malformed workspace row")
    return paths


def _workspace_changes(
    conn: Connection, migration: WorkspaceMigration
) -> tuple[tuple[UUID, ...], tuple[WorkspaceChange, ...]]:
    paths = _registry_paths(conn)
    changes: list[WorkspaceChange] = []
    for agent, path in paths.items():
        target = agent_workspace_path(migration.meiva_home, agent)
        if path == target:
            continue
        if any(
            path.is_relative_to(other) or other.is_relative_to(path)
            for peer, other in paths.items()
            if peer != agent
        ):
            raise ValueError(f"Overlapping registered Agent workspace: {path}")
        _ = require_external_directory(path, home=migration.host_home)
        for protected in (
            migration.host_home,
            migration.meiva_home,
            migration.user_home / ".claude",
            migration.user_home / ".codex",
            migration.user_home / ".gemini",
        ):
            if protected.is_relative_to(path) or (
                protected != migration.meiva_home and path.is_relative_to(protected)
            ):
                raise ValueError(f"Workspace source overlaps a protected directory: {path}")
        changes.append(WorkspaceChange(agent=agent, old=path, new=target))
    return tuple(paths), tuple(changes)


def _check_registry(conn: Connection, plan: MigrationPlan) -> None:
    paths = _registry_paths(conn)
    changes = {change.agent: change for change in plan.workspaces}
    if not changes.keys() <= paths.keys():
        raise ValueError("An Agent in the migration journal is no longer locally registered")
    for agent, current in paths.items():
        if current == agent_workspace_path(plan.meiva_home, agent):
            continue
        if (change := changes.get(agent)) is None or current != change.old:
            raise ValueError(f"Workspace registry changed since planning for {agent}")


def _workspace_operations(
    migration: WorkspaceMigration, changes: tuple[WorkspaceChange, ...]
) -> tuple[tuple[DirectoryMove, ...], tuple[FileEdit, ...]]:
    directories: list[DirectoryMove] = []
    files: list[FileEdit] = []
    cfg = migration.host_home / "host.json"
    before = _read_file(cfg)
    document = _JSON.validate_json(before)
    if "workspace_root" in document:
        del document["workspace_root"]
        files.append(_edit(cfg, before, json.dumps(document, indent=2) + "\n"))
    bindings = FileSessionRegistry(harness_sessions_dir(home=migration.database.parent))
    for change in changes:
        directories.append(_directory_move(change.old, change.new, owner=migration.host_home))
        claude = migration.user_home / ".claude"
        old_project = project_record_path(claude, change.old, "_").parent
        new_project = project_record_path(claude, change.new, "_").parent
        if old_project != new_project and _present(old_project):
            directories.append(_directory_move(old_project, new_project, owner=migration.host_home))
        files.extend(_binding_edits(bindings, change))
    sources = {move.source for move in directories}
    destinations = {move.destination for move in directories}
    if len(sources) != len(directories) or len(destinations) != len(directories):
        raise ValueError("Multiple workspaces own the same source or destination directory")
    return tuple(directories), tuple(files)


def _binding_edits(bindings: FileSessionRegistry, change: WorkspaceChange) -> Iterator[FileEdit]:
    prefix = str(change.agent.int)
    paths = (bindings.root / f"{prefix}.json", *bindings.root.glob(f"{prefix}.*.json"))
    for path in paths:
        if _present(path):
            _ = _require_file(path)
    for record in bindings.records(change.agent.int):
        if record.agent_id != change.agent.int or record.cwd != str(change.old):
            raise ValueError(f"Session binding does not name its old workspace: {change.agent}")
        path = bindings.path(change.agent.int, record.harness)
        before = _read_file(path)
        payload = _JSON.validate_json(before)
        payload["cwd"] = str(change.new)
        yield _edit(path, before, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _schedule_references(
    conn: Connection, owner: UUID | None, changes: tuple[WorkspaceChange, ...]
) -> Iterator[ScheduleReference]:
    if not changes:
        return
    rows = conn.execute(
        "SELECT id, enabled, script_text FROM schedules WHERE script_text IS NOT NULL"
    )
    for raw in object_sequence(rows.fetchall()):
        match raw:
            case (int() as schedule, int() as enabled, str() as script):
                files = tuple(change.old for change in changes if _references(script, change.old))
                if files:
                    yield ScheduleReference(
                        owner=owner, schedule=schedule, enabled=bool(enabled), workspaces=files
                    )
            case _:
                raise ValueError("Unexpected inline schedule script row")


def _references(script: str, old: Path) -> bool:
    paths = (str(old), f"{old.parent.name}/{old.name}")
    return any(
        re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(path) + r"(?![A-Za-z0-9_-])", script)
        for path in paths
    )


def _orphan_directories(home: Path, changes: tuple[WorkspaceChange, ...]) -> tuple[Path, ...]:
    root = workspaces_path(home)
    registered = {change.old for change in changes}
    return tuple(
        sorted(
            path
            for path in root.glob("*")
            if path.name.isdecimal() and path not in registered and _present(path)
        )
    )


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _require_file(path: Path) -> int:
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Migration needs a canonical regular file: {path}")
    return stat.S_IMODE(path.stat().st_mode)


def _require_database(path: Path) -> None:
    _ = _require_file(path)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if _present(sidecar):
            _ = _require_file(sidecar)


def _read_file(path: Path) -> str:
    _ = _require_file(path)
    return path.read_text(encoding="utf-8")


def _edit(path: Path, before: str, after: str) -> FileEdit:
    return FileEdit(path=path, before=before, after=after, mode=_require_file(path))


def _directory_move(source: Path, destination: Path, *, owner: Path) -> DirectoryMove:
    if source.resolve() != source or not source.is_dir():
        raise ValueError(f"Workspace source must be a canonical directory: {source}")
    if _present(destination) or destination.resolve() != destination:
        raise ValueError(f"Workspace destination is already occupied or unsafe: {destination}")
    info = source.stat()
    parent = destination.parent
    while not parent.exists():
        parent = parent.parent
    if info.st_dev != parent.stat().st_dev or info.st_uid != owner.stat().st_uid:
        raise ValueError(f"Workspace requires a same-volume, Host-owned directory: {source}")
    return DirectoryMove(
        source=source, destination=destination, device=info.st_dev, inode=info.st_ino
    )


def _moved(move: DirectoryMove) -> bool:
    if _present(move.source) == _present(move.destination):
        raise ValueError(
            f"Workspace move requires exactly one source or destination: {move.destination}"
        )
    moved = _present(move.destination)
    path = move.destination if moved else move.source
    if path.resolve() != path or not path.is_dir():
        raise ValueError(f"Workspace move path is no longer a canonical directory: {path}")
    info = path.stat()
    if (info.st_dev, info.st_ino) != (move.device, move.inode):
        raise ValueError(f"Workspace directory identity changed: {path}")
    return moved


def _check_operations(plan: MigrationPlan) -> None:
    for move in plan.directories:
        _ = _moved(move)
    for edit in plan.files:
        if _read_file(edit.path) not in (edit.before, edit.after):
            raise ValueError(f"Workspace migration file changed since planning: {edit.path}")


def _apply_move(
    move: DirectoryMove, *, forward: bool, rename: Callable[[Path, Path], None]
) -> None:
    source, target = (move.source, move.destination) if forward else (move.destination, move.source)
    if _moved(move) != forward:
        if target.resolve() != target:
            raise ValueError(f"Workspace destination has a symlink: {target}")
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        rename(source, target)
    # A retry may observe a rename that was interrupted before its directory sync.
    fsync_parent(target)
    if source.parent != target.parent:
        fsync_parent(source)


def _apply_file(edit: FileEdit, *, forward: bool) -> None:
    before, after = (edit.before, edit.after) if forward else (edit.after, edit.before)
    current = _read_file(edit.path)
    if current == before:
        write_text_atomic(edit.path, after, encoding="utf-8", mode=edit.mode, sync_parent=True)
    elif current == after:
        fsync_parent(edit.path)
    else:
        raise ValueError(f"Workspace migration file changed since planning: {edit.path}")


class _Arguments(argparse.Namespace):
    host_home: Path
    meiva_home: Path
    user_home: Path
    command: str


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--host-home", required=True, type=Path)
    _ = parser.add_argument("--meiva-home", required=True, type=Path)
    _ = parser.add_argument("--user-home", required=True, type=Path)
    modes = parser.add_mutually_exclusive_group(required=True)
    for command, help_text in (
        ("dry-run", "Show relocation, legacy schedule references, and unmapped directories."),
        ("apply", "Apply or resume relocation using the durable journal."),
        ("verify", "Confirm the applied paths while the Host database is still on v13."),
        ("rollback", "Restore the previous paths and configuration while still on v13."),
    ):
        _ = modes.add_argument(
            f"--{command}", dest="command", action="store_const", const=command, help=help_text
        )
    args = parser.parse_args(namespace=_Arguments())
    migration = WorkspaceMigration(
        args.host_home, args.meiva_home, args.user_home, sys.platform == "darwin"
    )
    try:
        if args.command == "dry-run":
            plan = migration.preview()
            _ = sys.stdout.write(plan.model_dump_json(indent=2, exclude={"files"}) + "\n")
        elif args.command == "apply":
            migration.apply()
        elif args.command == "verify":
            migration.verify()
        else:
            migration.rollback()
    except (OSError, RuntimeError, ValueError, SchemaVersionError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
