# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-registry.md
"""Import the legacy `host.json` Agent registry into host.db.

`import` runs at every Agent Host start. It is idempotent: while the legacy files are unchanged it
only compares a digest. It upserts the configured Agents and routes of a full `host.json`, the
managed children of `state/managed-chat-births.json` and the reservations of `state/births/`,
replaces the signed registry documents, then rebuilds the configuration from host.db inside the
same transaction and commits only if it equals the legacy view. It never writes a file: the
running host only reads `host.json`. `host_json_ops.py` holds the operator writes.
"""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Final

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_mapping

from ..config import (
    AgentConfig,
    NodeConfig,
    config_from_host_json,
    read_host_json,
)
from ..host_json import is_full_host_json
from ..registry_store import (
    REGISTRY_DOCUMENTS,
    RegistryConflictError,
    import_marker,
    mark_imported,
    read_registry,
    read_reservation,
    replace_documents,
    upsert_rows,
    write_reservation,
)
from ..retired_schedule_config import node_config_json
from .host_registry import (
    BirthReservation,
    HostRegistry,
    agent_row,
    managed_birth_scope,
    route_row,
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
class LegacySources:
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
    sources = read_legacy_sources(registry.home, config_path)
    digest = sources.digest()
    with registry.write() as conn:
        if import_marker(conn) == digest:
            return RegistryImport(digest, imported=False)
    home = registry.home
    legacy = (
        config_from_host_json(sources.raw, None, home=home)
        if is_full_host_json(sources.raw)
        else None
    )
    children = _managed_children(sources.managed, legacy)
    reservations = {
        receipt: BirthReservation.model_validate_json(body) for receipt, body in sources.journals
    }
    recorded_at = registry.recorded_at()
    with registry.write() as conn:
        written = _apply(
            conn,
            sources,
            digest,
            legacy,
            children,
            reservations,
            home=home,
            recorded_at=recorded_at,
        )
    return RegistryImport(
        digest,
        imported=True,
        configured=0 if legacy is None else len(legacy.agents),
        managed=len(children),
        routes=0 if legacy is None else len(legacy.routes),
        reservations=len(reservations),
        written=written,
    )


def _apply(
    conn: Connection,
    sources: LegacySources,
    digest: str,
    legacy: NodeConfig | None,
    children: Sequence[AgentConfig],
    reservations: dict[str, BirthReservation],
    *,
    home: Path,
    recorded_at: str,
) -> int:
    """Write the legacy registry into host.db, mark the import and prove it reproduces the source."""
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
    _verify(conn, sources.raw, legacy, children, reservations, home=home)
    return written


def read_legacy_sources(home: Path, config_path: Path) -> LegacySources:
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
    return LegacySources(raw, managed, tuple(journals))


def _managed_children(managed: bytes | None, legacy: NodeConfig | None) -> tuple[AgentConfig, ...]:
    if managed is None:
        return ()
    stored = NodeConfig.model_validate_json(node_config_json(managed))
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


def _legacy_differs(rebuilt: NodeConfig, legacy: NodeConfig) -> bool:
    configured = {entry.agent: entry for entry in rebuilt.agents}
    routes = {entry.agent: entry for entry in rebuilt.routes}
    return (
        any(configured.get(entry.agent) != entry for entry in legacy.agents)
        or any(routes.get(entry.agent) != entry for entry in legacy.routes)
        or rebuilt.model_dump(include=set(REGISTRY_DOCUMENTS))
        != legacy.model_dump(include=set(REGISTRY_DOCUMENTS))
    )


def _reservations_differ(conn: Connection, reservations: dict[str, BirthReservation]) -> bool:
    for receipt, reservation in reservations.items():
        body = read_reservation(conn, receipt)
        if body is None or (
            reservation.placement is not None
            and BirthReservation.model_validate_json(body) != reservation
        ):
            return True
    return False


def _verify(
    conn: Connection,
    raw: bytes,
    legacy: NodeConfig | None,
    children: Sequence[AgentConfig],
    reservations: dict[str, BirthReservation],
    *,
    home: Path,
) -> None:
    stored = read_registry(conn)
    if stored is None:
        raise RegistryConflictError("the registry import left no marker")
    rebuilt = config_from_host_json(raw, stored, home=home)
    managed = {
        entry.agent: entry
        for entry in (AgentConfig.model_validate_json(body) for body in stored.entries["managed"])
    }
    mismatch = (
        any(managed.get(entry.agent) != entry for entry in children)
        or (legacy is not None and _legacy_differs(rebuilt, legacy))
        or _reservations_differ(conn, reservations)
    )
    if mismatch:
        raise RegistryConflictError("host.db does not reproduce the legacy Agent registry")


def _to_json(value: object, *, indent: int | None = 2) -> str:
    body = _DOCUMENT_BODY.dump_json(value, indent=indent).decode()
    return body + "\n" if indent is not None else body
