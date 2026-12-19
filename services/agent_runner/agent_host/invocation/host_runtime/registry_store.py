# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-registry.md
"""The local Agent registry rows in `state/host.db`.

`host.json` is the node bootstrap; the Agent roster (configured Agents, managed children and
remote routes), the registry documents and the birth reservations live here. Rows hold
the validated JSON of each entry; the scalar columns are projections of that JSON for direct
SQL inspection.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal
from uuid import UUID

from pydantic import UUID7, TypeAdapter

from base.db.sqlite.write import read_transaction
from base.host.boundary.untyped import object_of

type RegistryKind = Literal["configured", "managed", "route"]
type RegistryStatus = Literal["active", "inactive", "remote"]

REGISTRY_KINDS: Final[tuple[RegistryKind, ...]] = ("configured", "managed", "route")
REGISTRY_DOCUMENTS: Final[tuple[str, ...]] = ("agent_numbering", "legacy_aliases")
# Existing host databases carry this internal document from the legacy host.json roster import;
# a fresh node writes it when its registry is seeded. Its presence marks a seeded registry.
_IMPORT_MARKER: Final[str] = "registry_import"

_SCHEMA: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS host_agent_registry (
        agent_uuid TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('configured', 'managed', 'route')),
        status TEXT NOT NULL CHECK (status IN ('active', 'inactive', 'directory', 'remote')),
        parent_uuid TEXT,
        harness TEXT,
        model TEXT,
        reasoning_effort TEXT,
        workspace_path TEXT,
        display_to_user INTEGER NOT NULL CHECK (display_to_user IN (0, 1)),
        entry_json TEXT NOT NULL,
        position INTEGER NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        host_node TEXT
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_host_agent_registry_kind ON host_agent_registry(kind, position)",
    """
    CREATE TABLE IF NOT EXISTS host_registry_documents (
        name TEXT PRIMARY KEY,
        body_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS host_birth_reservations (
        receipt TEXT PRIMARY KEY CHECK (length(receipt) = 64),
        body_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
)
_ROWS = TypeAdapter(list[tuple[str, str, str]])
_DOCUMENTS = TypeAdapter(list[tuple[str, str]])
_TEXT = TypeAdapter(tuple[str])


class RegistryConflictError(ValueError):
    """A registry write would change what an existing row already records."""


@dataclass(frozen=True, slots=True)
class RegistryRow:
    agent: str
    kind: RegistryKind
    status: RegistryStatus
    entry_json: str
    parent: str | None = None
    harness: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    workspace: str | None = None
    display_to_user: bool = True
    host_node: str | None = None


@dataclass(frozen=True, slots=True)
class StoredRegistry:
    entries: Mapping[RegistryKind, tuple[str, ...]]
    documents: Mapping[str, str]
    source_sha256: str


def registry_database(home: Path) -> Path:
    return home / "state" / "host.db"


def ensure_registry_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA:
        _ = conn.execute(statement)


def read_stored_registry(database: Path, *, timeout_s: float = 5.0) -> StoredRegistry | None:
    """The seeded registry, or None while this home has no Agent registry in host.db."""
    if not database.is_file():
        return None
    with read_transaction(database, timeout_s=timeout_s) as conn:
        return read_registry(conn)


def read_registry(conn: sqlite3.Connection) -> StoredRegistry | None:
    marker = import_marker(conn)
    if marker is None:
        return None
    rows = _ROWS.validate_python(
        object_of(
            conn.execute(
                "SELECT agent_uuid, kind, entry_json FROM host_agent_registry ORDER BY position"
            ).fetchall
        ),
        strict=True,
    )
    entries: dict[RegistryKind, list[str]] = {kind: [] for kind in REGISTRY_KINDS}
    for _agent, kind, entry_json in rows:
        entries[_kind(kind)].append(entry_json)
    placeholders = ",".join("?" for _ in REGISTRY_DOCUMENTS)
    documents = _DOCUMENTS.validate_python(
        object_of(
            conn.execute(
                "SELECT name, body_json FROM host_registry_documents "  # noqa: S608
                f"WHERE name IN ({placeholders})",
                REGISTRY_DOCUMENTS,
            ).fetchall
        ),
        strict=True,
    )
    return StoredRegistry(
        {kind: tuple(items) for kind, items in entries.items()}, dict(documents), marker
    )


def read_archived_parents(database: Path, *, timeout_s: float) -> dict[UUID, UUID]:
    """Read original edges for legacy Agents omitted from the live registry import."""
    with read_transaction(database, timeout_s=timeout_s) as conn:
        row = object_of(
            conn.execute(
                "SELECT body_json FROM host_registry_documents WHERE name = 'archived_agent_parents'"
            ).fetchone
        )
    if row is None:
        return {}
    return TypeAdapter(dict[UUID7, UUID7]).validate_json(_TEXT.validate_python(row)[0])


def import_marker(conn: sqlite3.Connection) -> str | None:
    table = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_registry_documents'"
        ).fetchone
    )
    if table is None:
        return None
    row = object_of(
        conn.execute(
            "SELECT body_json FROM host_registry_documents WHERE name = ?", (_IMPORT_MARKER,)
        ).fetchone
    )
    return None if row is None else _TEXT.validate_python(row, strict=True)[0]


def mark_imported(conn: sqlite3.Connection, source_sha256: str, *, recorded_at: str) -> None:
    _put_document(conn, _IMPORT_MARKER, source_sha256, recorded_at)


def stored_entries(conn: sqlite3.Connection) -> dict[str, tuple[RegistryKind, str]]:
    rows = _ROWS.validate_python(
        object_of(
            conn.execute("SELECT agent_uuid, kind, entry_json FROM host_agent_registry").fetchall
        ),
        strict=True,
    )
    return {agent: (_kind(kind), entry_json) for agent, kind, entry_json in rows}


def entries_of_kind(conn: sqlite3.Connection, kind: RegistryKind) -> tuple[str, ...]:
    rows = TypeAdapter(list[tuple[str]]).validate_python(
        object_of(
            conn.execute(
                "SELECT entry_json FROM host_agent_registry WHERE kind = ? ORDER BY position",
                (kind,),
            ).fetchall
        ),
        strict=True,
    )
    return tuple(body for (body,) in rows)


def stored_entry(conn: sqlite3.Connection, agent: str) -> tuple[RegistryKind, str] | None:
    row = object_of(
        conn.execute(
            "SELECT kind, entry_json FROM host_agent_registry WHERE agent_uuid = ?", (agent,)
        ).fetchone
    )
    if row is None:
        return None
    kind, entry_json = TypeAdapter(tuple[str, str]).validate_python(row, strict=True)
    return _kind(kind), entry_json


def upsert_rows(conn: sqlite3.Connection, rows: Iterable[RegistryRow], *, recorded_at: str) -> int:
    """Insert new rows after the existing ones and refresh changed rows; returns rows written."""
    existing = stored_entries(conn)
    head = object_of(conn.execute("SELECT MAX(position) FROM host_agent_registry").fetchone)
    position = TypeAdapter(tuple[int | None]).validate_python(head, strict=True)[0]
    following = 0 if position is None else position + 1
    written = 0
    for row in rows:
        prior = existing.get(row.agent)
        if prior is not None and prior[0] != row.kind:
            raise RegistryConflictError(f"Agent {row.agent} is already registered as {prior[0]}")
        if prior is not None and prior[1] == row.entry_json:
            continue
        values = (
            row.kind,
            row.status,
            row.parent,
            row.harness,
            row.model,
            row.reasoning_effort,
            row.workspace,
            int(row.display_to_user),
            row.entry_json,
            recorded_at,
            row.host_node,
        )
        if prior is None:
            _ = conn.execute(
                "INSERT INTO host_agent_registry (kind, status, parent_uuid, harness, model, "
                "reasoning_effort, workspace_path, display_to_user, entry_json, updated_at, "
                "host_node, agent_uuid, position, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, row.agent, following, recorded_at),
            )
            following += 1
        else:
            _ = conn.execute(
                "UPDATE host_agent_registry SET kind = ?, status = ?, parent_uuid = ?, "
                "harness = ?, model = ?, reasoning_effort = ?, workspace_path = ?, "
                "display_to_user = ?, entry_json = ?, updated_at = ?, "
                "host_node = COALESCE(?, host_node) WHERE agent_uuid = ?",
                (*values, row.agent),
            )
        existing[row.agent] = (row.kind, row.entry_json)
        written += 1
    return written


def replace_documents(
    conn: sqlite3.Connection, documents: Mapping[str, str | None], *, recorded_at: str
) -> None:
    for name, body in documents.items():
        if name not in REGISTRY_DOCUMENTS:
            raise ValueError(f"Unknown registry document: {name}")
        if body is None:
            _ = conn.execute("DELETE FROM host_registry_documents WHERE name = ?", (name,))
        else:
            _put_document(conn, name, body, recorded_at)


def read_reservation(conn: sqlite3.Connection, receipt: str) -> str | None:
    row = object_of(
        conn.execute(
            "SELECT body_json FROM host_birth_reservations WHERE receipt = ?", (receipt,)
        ).fetchone
    )
    return None if row is None else _TEXT.validate_python(row, strict=True)[0]


def write_reservation(
    conn: sqlite3.Connection, receipt: str, body_json: str, *, recorded_at: str
) -> None:
    _ = conn.execute(
        "INSERT INTO host_birth_reservations (receipt, body_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT (receipt) DO UPDATE SET body_json = excluded.body_json, "
        "updated_at = excluded.updated_at",
        (receipt, body_json, recorded_at),
    )


def _put_document(conn: sqlite3.Connection, name: str, body: str, recorded_at: str) -> None:
    _ = conn.execute(
        "INSERT INTO host_registry_documents (name, body_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT (name) DO UPDATE SET body_json = excluded.body_json, "
        "updated_at = excluded.updated_at",
        (name, body, recorded_at),
    )


def _kind(value: str) -> RegistryKind:
    for kind in REGISTRY_KINDS:
        if kind == value:
            return kind
    raise ValueError(f"Unknown registry kind: {value}")
