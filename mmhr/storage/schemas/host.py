"""The schema owner for `state/host.db`."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

from base.db.sqlite.schema import SchemaVersionError, SqliteSchema
from base.host.boundary.untyped import object_of, object_sequence
from base.paths import agent_workspace_path
from mmhr.storage.schemas.inbox_migration import drop_outbox
from mmhr.storage.schemas.shared import SCHEDULES_DDL

# One row per Agent this host has; an Agent without a row is not on this host.
_REGISTRY_DDL: Final[str] = """
CREATE TABLE host_agent_registry (
    agent_uuid TEXT PRIMARY KEY,
    runner TEXT NOT NULL CHECK (runner IN ('host', 'bridge', 'cloud')),
    entry_json TEXT NOT NULL,
    position INTEGER NOT NULL UNIQUE
) STRICT
"""
# The registry table as the version 4 to 5 step creates it.
_REGISTRY_V5_DDL: Final[str] = """
CREATE TABLE host_agent_registry (
    agent_uuid TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('configured', 'managed', 'route')),
    status TEXT NOT NULL CHECK (status IN ('active', 'inactive', 'remote')),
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
"""
# Sparse summary index of born-hidden flags derived from each agent.db (`user_shown`,
# `has_enabled_schedule`). Absent row means both are 0, so untouched hidden workers take zero rows.
_ROSTER_FLAGS_DDL: Final[str] = """
CREATE TABLE host_agent_roster_flags (
    agent_uuid TEXT PRIMARY KEY,
    user_shown INTEGER NOT NULL CHECK (user_shown IN (0, 1)),
    has_enabled_schedule INTEGER NOT NULL CHECK (has_enabled_schedule IN (0, 1))
) STRICT, WITHOUT ROWID
"""
_AGENT_CONTACTS_DDL: Final[str] = """
CREATE TABLE mcp_agent_contacts (
    agent_uuid TEXT PRIMARY KEY,
    last_contact_at TEXT NOT NULL
) STRICT, WITHOUT ROWID
"""
_FLEET_ALIASES_DDL: Final[str] = """
CREATE TABLE fleet_aliases (
    agent_uuid TEXT PRIMARY KEY,
    alias INTEGER UNIQUE NOT NULL CHECK (alias > 0),
    claim TEXT,
    claimed_at REAL,
    CHECK ((claim IS NULL) = (claimed_at IS NULL))
) STRICT, WITHOUT ROWID
"""
# One span of what the console showed the user; a null Agent says the user looked at none.
_ATTENTION_DDL: Final[tuple[str, ...]] = (
    """
CREATE TABLE user_attention_spans (
    span_id TEXT PRIMARY KEY,
    source_host TEXT NOT NULL,
    client_id TEXT NOT NULL,
    agent_uuid TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT
""",
    """
CREATE INDEX idx_user_attention_window ON user_attention_spans(source_host, ended_at)
""",
)
_REGISTRY_INDEX: Final[str] = (
    "CREATE INDEX idx_host_agent_registry_kind ON host_agent_registry(kind, position)"
)


_BINDINGS_DDL: Final[tuple[str, ...]] = (
    """
CREATE TABLE bridge_bindings (
    binding_id TEXT PRIMARY KEY CHECK (length(binding_id) = 32),
    agent_uuid TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('active', 'revoked'))
) STRICT
""",
    """
CREATE UNIQUE INDEX bridge_bindings_current ON bridge_bindings(agent_uuid)
    WHERE state <> 'revoked'
""",
    """
CREATE UNIQUE INDEX bridge_native_current ON bridge_bindings(provider, native_session_id)
    WHERE state <> 'revoked'
""",
)


class _ImportedNumber(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    alias: int
    agent: str


class _DirectoryFacts(BaseModel):
    """What the retired Agent directory recorded; `spawner` names the parent by its number."""

    model_config = ConfigDict(extra="ignore", strict=True)

    label: str | None
    spawner: str
    display_to_user: bool

    def parent(self, agents: Mapping[int, str]) -> str | None:
        kind, _, number = self.spawner.partition(":")
        return agents[int(number)] if kind == "agent" else None


class _ManagedBirth(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    parent: str | None = None
    spawner: str | None = None
    alias: int
    label: str | None = None
    display_to_user: bool = True


_NUMBERS = TypeAdapter(list[tuple[str, int]])
_IMPORTED = TypeAdapter(list[_ImportedNumber])
_TEXT_ROWS = TypeAdapter(list[tuple[str, str]])
_ENTRY = TypeAdapter(dict[str, JsonValue])


def _merge_numbers(conn: Connection) -> dict[str, int]:
    """Put the imported and the peers' Agent numbers into the one number table."""
    rows = _NUMBERS.validate_python(
        object_of(conn.execute("SELECT agent, alias FROM host_agent_numbers").fetchall)
    )
    numbers = dict(rows)
    documents = _TEXT_ROWS.validate_python(
        object_of(
            conn.execute(
                "SELECT name, body_json FROM host_registry_documents WHERE name = 'legacy_aliases'"
            ).fetchall
        )
    )
    known = [
        (item.agent, item.alias) for _, body in documents for item in _IMPORTED.validate_json(body)
    ]
    known += _NUMBERS.validate_python(
        object_of(conn.execute("SELECT agent, alias FROM host_remote_agent_numbers").fetchall)
    )
    for agent, number in known:
        if numbers.setdefault(agent, number) != number:
            raise ValueError(f"Agent {agent} has two numbers: {numbers[agent]} and {number}")
    held = {agent for agent, _ in rows}
    # The table's UNIQUE number refuses two Agents under one number.
    _ = conn.executemany(
        "INSERT INTO host_agent_numbers (agent, alias) VALUES (?, ?)",
        [(agent, number) for agent, number in numbers.items() if agent not in held],
    )
    return numbers


def _current_entry(
    agent: str, body: str, numbers: Mapping[str, int], agents: Mapping[int, str]
) -> dict[str, JsonValue]:
    """An Agent entry that names its parent, label and visibility itself."""
    entry = _ENTRY.validate_json(body)
    managed, directory = entry.pop("managed_birth", None), entry.pop("directory_facts", None)
    if managed is not None:
        born = _ManagedBirth.model_validate(managed)
        if numbers.get(agent) != born.alias:
            raise ValueError(f"Agent {agent} was born as {born.alias} but holds another number")
        entry["parent"] = born.parent or born.spawner
        entry["label"] = born.label or None
        entry["display_to_user"] = born.display_to_user
    elif directory is not None:
        facts = _DirectoryFacts.model_validate(directory)
        entry["parent"] = facts.parent(agents)
        entry["label"] = facts.label or None
        entry["display_to_user"] = facts.display_to_user
    return entry


def _one_number_table(conn: Connection) -> None:
    """Keep one record of Agent numbers and one shape of Agent entry."""
    numbers = _merge_numbers(conn)
    agents = {number: agent for agent, number in numbers.items()}
    rows = _TEXT_ROWS.validate_python(
        object_of(
            conn.execute(
                "SELECT agent_uuid, entry_json FROM host_agent_registry WHERE kind <> 'route'"
            ).fetchall
        )
    )
    entries = {agent: _current_entry(agent, body, numbers, agents) for agent, body in rows}
    _ = conn.execute("DROP INDEX idx_host_agent_registry_kind")
    _ = conn.execute("ALTER TABLE host_agent_registry RENAME TO host_agent_registry_v4")
    _ = conn.execute(_REGISTRY_V5_DDL)
    _ = conn.execute("INSERT INTO host_agent_registry SELECT * FROM host_agent_registry_v4")
    _ = conn.execute("DROP TABLE host_agent_registry_v4")
    _ = conn.execute(_REGISTRY_INDEX)
    for agent, entry in entries.items():
        _ = conn.execute(
            "UPDATE host_agent_registry SET parent_uuid = ?, display_to_user = ?, entry_json = ? "
            "WHERE agent_uuid = ?",
            (
                entry.get("parent"),
                int(entry.get("display_to_user") is not False),
                json.dumps(entry, ensure_ascii=False, separators=(",", ":")),
                agent,
            ),
        )
    _ = conn.execute("DROP TABLE host_remote_agent_numbers")
    _ = conn.execute(
        "DELETE FROM host_registry_documents "
        "WHERE name IN ('legacy_aliases', 'archived_agent_parents')"
    )


def _agent_contacts(conn: Connection) -> None:
    """Record each Cloud Personal Agent's last contact, starting from its last Inbox pull."""
    _ = conn.execute(_AGENT_CONTACTS_DDL)
    _ = conn.execute(
        "INSERT INTO mcp_agent_contacts (agent_uuid, last_contact_at) "
        "SELECT agent_uuid, max(pulled_at) FROM mcp_inbox_observations "
        "WHERE pulled_at IS NOT NULL GROUP BY agent_uuid"
    )


def _fleet_aliases(conn: Connection) -> None:
    """Replace the per-host Agent numbering with the fleet aliases, starting empty."""
    _ = conn.execute(_FLEET_ALIASES_DDL)
    _ = conn.execute("DROP TABLE host_agent_numbers")
    _ = conn.execute("DROP TABLE host_agent_number_head")
    _ = conn.execute("DELETE FROM host_registry_documents WHERE name = 'agent_numbering'")


_DDL: Final[str] = f"""
CREATE TABLE subscription_balances (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    source_host TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    expires_at TEXT,
    windows_json TEXT NOT NULL,
    PRIMARY KEY (provider, account)
) STRICT;

{";".join(_ATTENTION_DDL)};

CREATE TABLE mcp_oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    redirect_uris_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    agent_uuid TEXT,
    wakeability TEXT NOT NULL DEFAULT 'pull-only' CHECK (wakeability IN ('wakeable', 'pull-only'))
) STRICT;

CREATE TABLE mcp_oauth_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    code_challenge_method TEXT NOT NULL,
    scope TEXT NOT NULL,
    expires_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE mcp_oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    token_kind TEXT NOT NULL,
    client_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    expires_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
) STRICT;

{";".join(_BINDINGS_DDL)};

{_REGISTRY_DDL.strip()};

CREATE TABLE host_registry_documents (
    name TEXT PRIMARY KEY,
    body_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE schedule_runs (
    schedule_id INTEGER NOT NULL,
    nominal_fire_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'succeeded', 'failed', 'interrupted')),
    pgid INTEGER NOT NULL CHECK (pgid > 1),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    CHECK ((state = 'running') = (finished_at IS NULL)),
    PRIMARY KEY (schedule_id, nominal_fire_at)
) STRICT, WITHOUT ROWID;

{_FLEET_ALIASES_DDL.strip()};

CREATE TABLE mcp_event_subscriptions (
    id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES mcp_oauth_clients(client_id) ON DELETE CASCADE,
    agent_uuid TEXT NOT NULL,
    event_types_json TEXT NOT NULL,
    delivery_mode TEXT NOT NULL,
    webhook_url TEXT,
    hmac_secret TEXT,
    created_at TEXT NOT NULL,
    last_cursor INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    prev_hmac_secret TEXT,
    prev_secret_until TEXT
) STRICT;

{_AGENT_CONTACTS_DDL.strip()};

{_ROSTER_FLAGS_DDL.strip()};

{SCHEDULES_DDL}
"""


def _one_inbox(conn: Connection) -> None:
    """Drop the outbox, as `agent.db` does, and the write-only Inbox observations."""
    drop_outbox(conn)
    _ = conn.execute("DROP TABLE mcp_inbox_observations")


def _drop_registry_projections(conn: Connection) -> None:
    """Drop the registry columns nothing read; each value stays in `entry_json`."""
    for column in (
        "parent_uuid",
        "harness",
        "model",
        "reasoning_effort",
        "workspace_path",
        "display_to_user",
        "created_at",
        "updated_at",
    ):
        _ = conn.execute(f"ALTER TABLE host_agent_registry DROP COLUMN {column}")


def _one_binding_scope(conn: Connection) -> None:
    """Drop bindings' `generation` (never above 1) and the token digests: the token file decides."""
    _ = conn.execute("DROP TABLE local_mcp_tokens")
    _ = conn.execute("ALTER TABLE bridge_bindings RENAME TO bridge_bindings_8")
    _ = conn.execute("DROP INDEX bridge_bindings_current")
    _ = conn.execute("DROP INDEX bridge_native_current")
    for statement in _BINDINGS_DDL:
        _ = conn.execute(statement)
    _ = conn.execute(
        "INSERT INTO bridge_bindings SELECT binding_id, agent_uuid, provider, native_session_id, "
        "state FROM bridge_bindings_8"
    )
    _ = conn.execute("DROP TABLE bridge_bindings_8")


def _hosted_agents_only(conn: Connection) -> None:
    """A registry row now means this host has the Agent, and says who runs it: drop the routes
    to other hosts, the columns and entry keys that repeated both facts, and fill `runner`."""
    _ = conn.execute("ALTER TABLE host_agent_registry RENAME TO host_agent_registry_10")
    _ = conn.execute(_REGISTRY_DDL)
    # A revoked binding still means the Agent's turns never ran here.
    _ = conn.execute(
        "INSERT INTO host_agent_registry (agent_uuid, runner, entry_json, position) "
        "SELECT agent_uuid, CASE "
        "WHEN agent_uuid IN (SELECT agent_uuid FROM bridge_bindings) THEN 'bridge' "
        "WHEN json_extract(entry_json, '$.record_free') THEN 'cloud' "
        "ELSE 'host' END, "
        "json_remove(entry_json, '$.host_node', '$.record_free'), position "
        "FROM host_agent_registry_10 WHERE kind <> 'route'"
    )
    _ = conn.execute("DROP TABLE host_agent_registry_10")


def _attention_by_uuid(conn: Connection) -> None:
    """Name the Agent of an attention span by UUID. Spans that named a number are dropped: what
    a number means changed over time and a row does not say which meaning wrote it, so nothing in
    this database can name the Agent."""
    _ = conn.execute("ALTER TABLE user_attention_spans RENAME TO user_attention_spans_11")
    for statement in _ATTENTION_DDL:
        _ = conn.execute(statement)
    _ = conn.execute(
        "INSERT INTO user_attention_spans (span_id, source_host, client_id, started_at, "
        "ended_at, updated_at) SELECT span_id, source_host, client_id, started_at, ended_at, "
        "updated_at FROM user_attention_spans_11 WHERE agent_id IS NULL"
    )
    _ = conn.execute("DROP TABLE user_attention_spans_11")


def _roster_flags(conn: Connection) -> None:
    """Create the sparse roster-flags index populated from each agent.db on boot and write."""
    _ = conn.execute(_ROSTER_FLAGS_DDL)


def _remove_workspace_paths(conn: Connection, *, meiva_home: Path | None = None) -> None:
    """Only a completed offline relocation makes the stored path safe to discard."""
    rows = conn.execute(
        "SELECT agent_uuid, json_extract(entry_json, '$.workspace'), "
        "json_extract(entry_json, '$.moving') FROM host_agent_registry WHERE runner <> 'cloud'"
    )
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as agent, str() as previous, None) if meiva_home is not None:
                workspace = agent_workspace_path(meiva_home, UUID(agent))
                if (
                    previous == str(workspace)
                    and workspace.is_dir()
                    and workspace.resolve() == workspace
                ):
                    continue
            case _:
                pass
        raise SchemaVersionError("Complete the offline Agent workspace migration before upgrading")
    _ = conn.execute(
        "UPDATE host_agent_registry SET entry_json = "
        "json_remove(entry_json, '$.workspace', '$.fork_origin.source_workspace')"
    )


_FLEET_ALIASES_VERSION: Final = 10
_HOSTED_AGENTS_VERSION: Final = 11
_ATTENTION_UUID_VERSION: Final = 12
WORKSPACE_PATHS_VERSION: Final = 13
HOST_DB_VERSION: Final = 14

HOST_DB: Final[SqliteSchema] = SqliteSchema(
    version=HOST_DB_VERSION,
    ddl=_DDL,
    migrations=(
        (4, 5, _one_number_table),
        (5, 6, _agent_contacts),
        (6, 7, _one_inbox),
        (7, 8, _drop_registry_projections),
        (8, 9, _one_binding_scope),
        (_FLEET_ALIASES_VERSION - 1, _FLEET_ALIASES_VERSION, _fleet_aliases),
        (_FLEET_ALIASES_VERSION, _HOSTED_AGENTS_VERSION, _hosted_agents_only),
        (_HOSTED_AGENTS_VERSION, _ATTENTION_UUID_VERSION, _attention_by_uuid),
        (_ATTENTION_UUID_VERSION, WORKSPACE_PATHS_VERSION, _roster_flags),
        (WORKSPACE_PATHS_VERSION, HOST_DB_VERSION, _remove_workspace_paths),
    ),
)


def host_db_at(meiva_home: Path) -> SqliteSchema:
    """Supply the workspace authority to the one upgrade that verifies old paths."""
    migration = partial(_remove_workspace_paths, meiva_home=meiva_home)
    return replace(
        HOST_DB,
        migrations=(
            *HOST_DB.migrations[:-1],
            (WORKSPACE_PATHS_VERSION, HOST_DB_VERSION, migration),
        ),
    )
