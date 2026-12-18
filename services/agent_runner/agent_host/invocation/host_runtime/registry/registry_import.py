# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-registry.md
"""Import a full `host.json` Agent registry into host.db.

`import` runs at every Agent Host start and before an offline birth; a fresh node is enrolled
through it. It is idempotent: while `host.json` is unchanged it only compares a digest. It upserts
the configured Agents and routes of a full `host.json`, replaces the signed registry documents,
then rebuilds the configuration from host.db inside the same transaction and commits only if it
equals the file's view. It never writes a file: the running host only reads `host.json`, and no
tool writes it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_mapping

from ..config import (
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
    replace_documents,
    upsert_rows,
)
from .host_registry import HostRegistry, agent_row, route_row

_DOCUMENT_BODY = TypeAdapter(object)


@dataclass(frozen=True, slots=True)
class RegistryImport:
    source_sha256: str
    imported: bool
    configured: int = 0
    routes: int = 0
    written: int = 0


def import_legacy_registry(registry: HostRegistry, config_path: Path) -> RegistryImport:
    home = registry.home
    raw = read_host_json(config_path, home=home)
    digest = hashlib.sha256(raw).hexdigest()
    with registry.write() as conn:
        if import_marker(conn) == digest:
            return RegistryImport(digest, imported=False)
    legacy = config_from_host_json(raw, None, home=home) if is_full_host_json(raw) else None
    recorded_at = registry.recorded_at()
    with registry.write() as conn:
        written = _apply(conn, raw, digest, legacy, home=home, recorded_at=recorded_at)
    return RegistryImport(
        digest,
        imported=True,
        configured=0 if legacy is None else len(legacy.agents),
        routes=0 if legacy is None else len(legacy.routes),
        written=written,
    )


def _apply(
    conn: Connection,
    raw: bytes,
    digest: str,
    legacy: NodeConfig | None,
    *,
    home: Path,
    recorded_at: str,
) -> int:
    """Write the file's registry into host.db, mark the import and prove it reproduces the file."""
    if import_marker(conn) is None and legacy is None:
        raise ValueError("host.json is a node bootstrap but host.db has no Agent registry")
    configured = () if legacy is None else legacy.agents
    routes = () if legacy is None else legacy.routes
    rows = [
        *(agent_row(entry, "configured") for entry in configured),
        *(route_row(route) for route in routes),
    ]
    written = upsert_rows(conn, rows, recorded_at=recorded_at)
    if legacy is not None:
        replace_documents(conn, _documents(legacy), recorded_at=recorded_at)
    mark_imported(conn, digest, recorded_at=recorded_at)
    _verify(conn, raw, legacy, home=home)
    return written


def _documents(legacy: NodeConfig) -> dict[str, str | None]:
    dumped = object_mapping(
        legacy.model_dump(mode="json", include=set(REGISTRY_DOCUMENTS), exclude_unset=True)
    )
    return {
        name: _to_json(dumped[name], indent=None) if name in dumped else None
        for name in REGISTRY_DOCUMENTS
    }


def _legacy_differs(rebuilt: NodeConfig, legacy: NodeConfig) -> bool:
    configured = {entry.agent: entry for entry in rebuilt.agents}
    routes = {entry.agent: entry for entry in rebuilt.routes}
    return (
        any(configured.get(entry.agent) != entry for entry in legacy.agents)
        or any(routes.get(entry.agent) != entry for entry in legacy.routes)
        or rebuilt.model_dump(include=set(REGISTRY_DOCUMENTS))
        != legacy.model_dump(include=set(REGISTRY_DOCUMENTS))
    )


def _verify(conn: Connection, raw: bytes, legacy: NodeConfig | None, *, home: Path) -> None:
    stored = read_registry(conn)
    if stored is None:
        raise RegistryConflictError("the registry import left no marker")
    rebuilt = config_from_host_json(raw, stored, home=home)
    if legacy is not None and _legacy_differs(rebuilt, legacy):
        raise RegistryConflictError("host.db does not reproduce the host.json Agent registry")


def _to_json(value: object, *, indent: int | None = 2) -> str:
    body = _DOCUMENT_BODY.dump_json(value, indent=indent).decode()
    return body + "\n" if indent is not None else body
