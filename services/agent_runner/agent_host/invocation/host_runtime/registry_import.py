# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-registry.md
"""Move the legacy `host.json` Agent registry into host.db, and back for a rollback.

`import` runs at every Agent Host start. It is idempotent: while the legacy files are unchanged it
only compares a digest. It upserts the configured Agents and routes of a full `host.json`, the
managed children of `state/managed-chat-births.json` and the reservations of `state/births/`,
replaces the signed registry documents, then rebuilds the configuration from host.db inside the
same transaction and commits only if it equals the legacy view. It never rewrites a file.

`shrink` backs up the legacy files, then rewrites `host.json` to its node bootstrap and retires the
managed-births file and the reservation directory. `export` renders all three back from host.db,
so a release that predates the registry can start on this home again.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import stat
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Final

from pydantic import TypeAdapter

from base.host.atomic_io import write_text_atomic
from base.host.boundary.untyped import object_mapping

from .config import (
    AgentConfig,
    NodeConfig,
    compose_node_json,
    is_full_host_json,
    node_bootstrap,
    read_config,
    read_host_json,
    require_directory,
)
from .host_registry import (
    BirthReservation,
    HostRegistry,
    agent_row,
    managed_birth_scope,
    route_row,
)
from .registry_store import (
    REGISTRY_DOCUMENTS,
    RegistryConflictError,
    import_marker,
    mark_imported,
    read_registry,
    read_reservation,
    read_reservations,
    replace_documents,
    upsert_rows,
    write_reservation,
)

_RECEIPT_CHARS: Final[frozenset[str]] = frozenset("0123456789abcdef")
_DOCUMENT_BODY = TypeAdapter(object)


@dataclass(frozen=True, slots=True)
class RegistryImport:
    source_sha256: str
    imported: bool
    configured: int = 0
    managed: int = 0
    routes: int = 0
    reservations: int = 0
    written: int = 0


@dataclass(frozen=True, slots=True)
class RegistryShrink:
    backup_dir: str | None
    bytes_before: int
    bytes_after: int


@dataclass(frozen=True, slots=True)
class _LegacySources:
    raw: bytes
    managed: bytes | None
    journals: tuple[tuple[str, bytes], ...]

    def digest(self) -> str:
        hasher = hashlib.sha256()
        for name, body in (
            ("host.json", self.raw),
            ("managed", self.managed or b""),
            *self.journals,
        ):
            hasher.update(f"{name}:{len(body)}:".encode())
            hasher.update(body)
        return hasher.hexdigest()

    def legacy(self) -> bool:
        return self.managed is not None or bool(self.journals) or is_full_host_json(self.raw)


def births_dir(home: Path) -> Path:
    return home / "state" / "births"


def import_legacy_registry(registry: HostRegistry, config_path: Path) -> RegistryImport:
    sources = _read_sources(registry.home, config_path)
    digest = sources.digest()
    with registry.write() as conn:
        if import_marker(conn) == digest:
            return RegistryImport(digest, imported=False)
    legacy = NodeConfig.model_validate_json(sources.raw) if is_full_host_json(sources.raw) else None
    children = _managed_children(sources.managed, legacy)
    reservations = {
        receipt: BirthReservation.model_validate_json(body) for receipt, body in sources.journals
    }
    recorded_at = registry.recorded_at()
    with registry.write() as conn:
        if import_marker(conn) is None and legacy is None:
            raise ValueError("host.json is a node bootstrap but host.db has no Agent registry")
        configured = () if legacy is None else legacy.agents
        routes = () if legacy is None else legacy.routes
        rows = [
            *(agent_row(entry, "configured") for entry in configured),
            *(agent_row(entry, "managed") for entry in children),
            *(route_row(route) for route in routes),
        ]
        written = upsert_rows(conn, rows, recorded_at=recorded_at)
        if legacy is not None:
            replace_documents(conn, _documents(legacy), recorded_at=recorded_at)
        for receipt, reservation in reservations.items():
            _merge_reservation(conn, receipt, reservation, recorded_at)
        mark_imported(conn, digest, recorded_at=recorded_at)
        _verify(conn, sources.raw, legacy, children, reservations)
    return RegistryImport(
        digest,
        imported=True,
        configured=0 if legacy is None else len(legacy.agents),
        managed=len(children),
        routes=0 if legacy is None else len(legacy.routes),
        reservations=len(reservations),
        written=written,
    )


def shrink_host_json(registry: HostRegistry, config_path: Path) -> RegistryShrink:
    """Rewrite `host.json` to its bootstrap after a verified import; keep the legacy files."""
    home = registry.home
    _ = import_legacy_registry(registry, config_path)
    sources = _read_sources(home, config_path)
    before = read_config(config_path, home=home)
    if not sources.legacy():
        return RegistryShrink(None, len(sources.raw), len(sources.raw))
    backup = _backup(home, config_path, registry.recorded_at())
    body = _to_json(node_bootstrap(sources.raw))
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
            conn, _read_sources(home, config_path).digest(), recorded_at=registry.recorded_at()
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
            conn, _read_sources(home, config_path).digest(), recorded_at=registry.recorded_at()
        )
    return backup


def _read_sources(home: Path, config_path: Path) -> _LegacySources:
    raw = read_host_json(config_path, home=home)
    managed_path = managed_birth_scope(home)
    managed = managed_path.read_bytes() if managed_path.is_file() else None
    journals: list[tuple[str, bytes]] = []
    directory = births_dir(home)
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            receipt = path.name.removesuffix(".json")
            if (
                path.suffix != ".json"
                or len(receipt) != 64
                or not set(receipt) <= _RECEIPT_CHARS
                or not stat.S_ISREG(path.lstat().st_mode)
            ):
                raise ValueError(f"unexpected entry in the birth reservations: {path.name}")
            journals.append((receipt, path.read_bytes()))
    return _LegacySources(raw, managed, tuple(journals))


def _managed_children(managed: bytes | None, legacy: NodeConfig | None) -> tuple[AgentConfig, ...]:
    if managed is None:
        return ()
    stored = NodeConfig.model_validate_json(managed)
    if legacy is not None and (
        (stored.cluster, stored.node, stored.genesis_digest)
        != (legacy.cluster, legacy.node, legacy.genesis_digest)
    ):
        raise RegistryConflictError("the managed-births file belongs to another node")
    return tuple(entry for entry in stored.agents if entry.managed_birth is not None)


def _documents(legacy: NodeConfig) -> dict[str, str | None]:
    dumped = object_mapping(
        legacy.model_dump(mode="json", include=set(REGISTRY_DOCUMENTS), exclude_unset=True)
    )
    return {
        name: _to_json(dumped[name], indent=None) if name in dumped else None
        for name in REGISTRY_DOCUMENTS
    }


def _merge_reservation(
    conn: Connection, receipt: str, reservation: BirthReservation, recorded_at: str
) -> None:
    body = read_reservation(conn, receipt)
    if body is not None:
        stored = BirthReservation.model_validate_json(body)
        if stored == reservation or reservation.placement is None:
            return
        if stored.placement is not None:
            raise RegistryConflictError(f"birth reservation {receipt} differs from host.db")
    write_reservation(conn, receipt, reservation.model_dump_json(), recorded_at=recorded_at)


def _verify(
    conn: Connection,
    raw: bytes,
    legacy: NodeConfig | None,
    children: Sequence[AgentConfig],
    reservations: dict[str, BirthReservation],
) -> None:
    stored = read_registry(conn)
    if stored is None:
        raise RegistryConflictError("the registry import left no marker")
    rebuilt = NodeConfig.model_validate_json(compose_node_json(node_bootstrap(raw), stored))
    managed = {
        entry.agent: entry
        for entry in (AgentConfig.model_validate_json(body) for body in stored.entries["managed"])
    }
    mismatch = any(managed.get(entry.agent) != entry for entry in children)
    if legacy is not None:
        configured = {entry.agent: entry for entry in rebuilt.agents}
        routes = {entry.agent: entry for entry in rebuilt.routes}
        mismatch = (
            mismatch
            or any(configured.get(entry.agent) != entry for entry in legacy.agents)
            or any(routes.get(entry.agent) != entry for entry in legacy.routes)
            or rebuilt.model_dump(include=set(REGISTRY_DOCUMENTS))
            != legacy.model_dump(include=set(REGISTRY_DOCUMENTS))
        )
    for receipt, reservation in reservations.items():
        body = read_reservation(conn, receipt)
        if body is None or (
            reservation.placement is not None
            and BirthReservation.model_validate_json(body) != reservation
        ):
            mismatch = True
    if mismatch:
        raise RegistryConflictError("host.db does not reproduce the legacy Agent registry")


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
