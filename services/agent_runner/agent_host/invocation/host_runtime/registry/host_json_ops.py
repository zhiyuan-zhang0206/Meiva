# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-registry.md
"""Operator writes of `host.json`: shrink it to the node bootstrap, or export the legacy files.

The running host never writes `host.json`; only this module, run as an operator or deploy-tooling
command, does. `shrink` imports first, backs up the legacy files, writes the bootstrap and keeps it
only if `read_config` is unchanged; it then retires the managed-births file and `state/births/`.
`export` renders all three back from host.db so a release that predates the registry can start on
this home again.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from base.host.atomic_io import write_text_atomic

from ..config import read_config, require_directory
from ..host_json import written_bootstrap
from ..registry_store import RegistryConflictError, mark_imported, read_reservations
from .host_registry import HostRegistry, managed_birth_scope
from .registry_import import births_dir, import_legacy_registry, read_legacy_sources

_DOCUMENT_BODY = TypeAdapter(object)


@dataclass(frozen=True, slots=True)
class RegistryShrink:
    backup_dir: str | None
    bytes_before: int
    bytes_after: int


def shrink_host_json(registry: HostRegistry, config_path: Path) -> RegistryShrink:
    """Rewrite `host.json` to its bootstrap after a verified import; keep the legacy files."""
    home = registry.home
    _ = import_legacy_registry(registry, config_path)
    sources = read_legacy_sources(home, config_path)
    before = read_config(config_path, home=home)
    if not sources.legacy():
        return RegistryShrink(None, len(sources.raw), len(sources.raw))
    backup = _backup(home, config_path, registry.recorded_at())
    body = _to_json(written_bootstrap(sources.raw, home=home))
    _write_private(config_path, body)
    try:
        after = read_config(config_path, home=home)
    except Exception:
        _ = shutil.copy2(backup / config_path.name, config_path)
        raise
    if after != before:
        _ = shutil.copy2(backup / config_path.name, config_path)
        raise RegistryConflictError("the node bootstrap does not reproduce the configuration")
    managed = managed_birth_scope(home)
    managed.unlink(missing_ok=True)
    if births_dir(home).is_dir():
        shutil.rmtree(births_dir(home))
    with registry.write() as conn:
        mark_imported(
            conn,
            read_legacy_sources(home, config_path).digest(),
            recorded_at=registry.recorded_at(),
        )
    return RegistryShrink(str(backup), len(sources.raw), len(body.encode()))


def export_legacy_registry(registry: HostRegistry, config_path: Path) -> Path:
    """Render the full legacy `host.json`, managed-births file and reservations from host.db."""
    home = registry.home
    config = read_config(config_path, home=home)
    backup = _backup(home, config_path, registry.recorded_at())
    children = registry.managed_children()
    with registry.write() as conn:
        reservations = read_reservations(conn)
    _write_private(config_path, config.model_dump_json(indent=2, exclude_unset=True) + "\n")
    if children:
        combined = config.model_copy(update={"agents": [*config.agents, *children]})
        _write_private(
            managed_birth_scope(home), combined.model_dump_json(indent=2, exclude_unset=True) + "\n"
        )
    if reservations:
        births_dir(home).mkdir(mode=0o700, parents=True, exist_ok=True)
    for receipt, body in sorted(reservations.items()):
        _write_private(births_dir(home) / f"{receipt}.json", body)
    with registry.write() as conn:
        mark_imported(
            conn,
            read_legacy_sources(home, config_path).digest(),
            recorded_at=registry.recorded_at(),
        )
    return backup


def _backup(home: Path, config_path: Path, stamp: str) -> Path:
    safe = "".join(char if char.isalnum() else "-" for char in stamp)
    root = home / "state" / "backups"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = root / f"registry-{safe}"
    attempt = 1
    while True:
        try:
            backup.mkdir(mode=0o700)
            break
        except FileExistsError:
            attempt += 1
            backup = root / f"registry-{safe}-{attempt}"
    _ = shutil.copy2(config_path, backup / config_path.name)
    managed = managed_birth_scope(home)
    if managed.is_file():
        _ = shutil.copy2(managed, backup / managed.name)
    if births_dir(home).is_dir():
        _ = shutil.copytree(births_dir(home), backup / "births")
    return backup


def _to_json(value: object, *, indent: int | None = 2) -> str:
    body = _DOCUMENT_BODY.dump_json(value, indent=indent).decode()
    return body + "\n" if indent is not None else body


def _write_private(path: Path, body: str) -> None:
    write_text_atomic(path, body, encoding="utf-8", mode=0o600, sync_parent=True)


class _Arguments(argparse.Namespace):
    action: str
    home: Path
    config: Path | None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import, shrink or export the host.json Agent registry held in host.db."
    )
    _ = parser.add_argument("action", choices=("import", "shrink", "export"))
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--config", type=Path, default=None)
    args = _Arguments()
    _ = parser.parse_args(argv, namespace=args)
    home = require_directory(args.home)
    config_path = home / "host.json" if args.config is None else args.config
    registry = HostRegistry(home, darwin=sys.platform == "darwin", now=lambda: datetime.now(UTC))
    if args.action == "import":
        result: object = asdict(import_legacy_registry(registry, config_path))
    elif args.action == "shrink":
        result = asdict(shrink_host_json(registry, config_path))
    else:
        result = {"backup_dir": str(export_legacy_registry(registry, config_path))}
    _ = sys.stdout.write(_to_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
