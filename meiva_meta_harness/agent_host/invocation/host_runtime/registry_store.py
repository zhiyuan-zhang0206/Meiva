# meiva:link meiva_meta_harness/agent_host/lifecycle/docs/host-registry.md
"""The local Agent registry rows in `state/host.db`.

`host.json` is the node bootstrap; the Agents this host has live here, one row each holding
who runs it and the validated JSON of its entry. An Agent with no row is not on this host.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from meiva_meta_harness.storage.schemas.host import HOST_DB

# Existing host databases carry this internal document from the legacy host.json roster import;
# a fresh node writes it when its registry is seeded. Its presence marks a seeded registry.
_IMPORT_MARKER: Final[str] = "registry_import"

_ROWS = TypeAdapter(list[tuple[str, str, str]])
_ENTRIES = TypeAdapter(list[tuple[str, str]])
# An entry is read as its stored JSON with the row's `runner`. All of them come in one row: each
# row fetched can wait for the interpreter's lock while another thread computes.
_SELECT_ENTRIES: Final[str] = (
    "SELECT json_group_array(json_array(agent_uuid, entry) ORDER BY position) FROM (SELECT "
    "agent_uuid, position, json_set(entry_json, '$.runner', runner) || '' AS entry "
    "FROM host_agent_registry)"
)
_SELECT_ENTRY: Final[str] = (
    "SELECT json_set(entry_json, '$.runner', runner) FROM host_agent_registry WHERE agent_uuid = ?"
)
_TEXT = TypeAdapter(tuple[str])


class TransferVerdict(StrEnum):
    """What this Host, as the target of a move, has decided about one transfer. Written once."""

    ACCEPTED = "accepted"
    GIVEN_UP = "given-up"


class RegistryConflictError(ValueError):
    """A registry write would change what an existing row already records."""


@dataclass(frozen=True, slots=True)
class RegistryRow:
    agent: str
    runner: str
    entry_json: str


@dataclass(frozen=True, slots=True)
class StoredRegistry:
    entries: tuple[str, ...]
    source_sha256: str


def registry_database(home: Path) -> Path:
    return home / "state" / "host.db"


def read_stored_registry(database: Path, *, timeout_s: float = 5.0) -> StoredRegistry | None:
    """The seeded registry, or None while this home has no Agent registry in host.db."""
    if not database.is_file():
        return None
    with HOST_DB.read(database, timeout_s=timeout_s) as conn:
        return read_registry(conn)


def read_registry(conn: sqlite3.Connection) -> StoredRegistry | None:
    marker = import_marker(conn)
    if marker is None:
        return None
    entries = tuple(stored_entries(conn).values())
    return StoredRegistry(entries, marker)


def import_marker(conn: sqlite3.Connection) -> str | None:
    row = object_of(
        conn.execute(
            "SELECT body_json FROM host_registry_documents WHERE name = ?", (_IMPORT_MARKER,)
        ).fetchone
    )
    return None if row is None else _TEXT.validate_python(row, strict=True)[0]


def mark_imported(conn: sqlite3.Connection, source_sha256: str, *, recorded_at: str) -> None:
    _put_document(conn, _IMPORT_MARKER, source_sha256, recorded_at)


def stored_entries(conn: sqlite3.Connection) -> dict[str, str]:
    """Every registered Agent's entry, in registration order."""
    row = object_of(conn.execute(_SELECT_ENTRIES).fetchone)
    return dict(_ENTRIES.validate_json(_TEXT.validate_python(row, strict=True)[0]))


def stored_entry(conn: sqlite3.Connection, agent: str) -> str | None:
    row = object_of(conn.execute(_SELECT_ENTRY, (agent,)).fetchone)
    return None if row is None else _TEXT.validate_python(row, strict=True)[0]


def upsert_rows(conn: sqlite3.Connection, rows: Iterable[RegistryRow]) -> int:
    """Insert new rows after the existing ones and refresh changed rows; returns rows written."""
    stored = _ROWS.validate_python(
        object_of(
            conn.execute("SELECT agent_uuid, runner, entry_json FROM host_agent_registry").fetchall
        ),
        strict=True,
    )
    existing = {agent: RegistryRow(agent, runner, body) for agent, runner, body in stored}
    head = object_of(conn.execute("SELECT MAX(position) FROM host_agent_registry").fetchone)
    position = TypeAdapter(tuple[int | None]).validate_python(head, strict=True)[0]
    following = 0 if position is None else position + 1
    written = 0
    for row in rows:
        prior = existing.get(row.agent)
        if prior == row:
            continue
        if prior is None:
            _ = conn.execute(
                "INSERT INTO host_agent_registry (runner, entry_json, agent_uuid, position) "
                "VALUES (?, ?, ?, ?)",
                (row.runner, row.entry_json, row.agent, following),
            )
            following += 1
        else:
            _ = conn.execute(
                "UPDATE host_agent_registry SET runner = ?, entry_json = ? WHERE agent_uuid = ?",
                (row.runner, row.entry_json, row.agent),
            )
        existing[row.agent] = row
        written += 1
    return written


def _put_document(conn: sqlite3.Connection, name: str, body: str, recorded_at: str) -> None:
    _ = conn.execute(
        "INSERT INTO host_registry_documents (name, body_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT (name) DO UPDATE SET body_json = excluded.body_json, "
        "updated_at = excluded.updated_at",
        (name, body, recorded_at),
    )


def transfer_verdict(conn: sqlite3.Connection, transfer_id: str) -> TransferVerdict | None:
    row = object_of(
        conn.execute(
            "SELECT body_json FROM host_registry_documents WHERE name = ?",
            (f"move:{transfer_id}",),
        ).fetchone
    )
    return None if row is None else TransferVerdict(_TEXT.validate_python(row, strict=True)[0])


def decide_transfer(
    conn: sqlite3.Connection, transfer_id: str, verdict: TransferVerdict, *, recorded_at: str
) -> None:
    """Fails on a transfer that is already decided: a verdict is never replaced."""
    _ = conn.execute(
        "INSERT INTO host_registry_documents (name, body_json, updated_at) VALUES (?, ?, ?)",
        (f"move:{transfer_id}", verdict.value, recorded_at),
    )
