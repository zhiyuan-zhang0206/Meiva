from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Final

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.host_bootstrap import DEFAULT_HOST_PORT, default_local_token_file

from .fs_ops import write_bytes_atomic

# The Agent registry tables belong to host_runtime's `registry_store.py`; this package cannot
# import host_runtime, and `test_host_registry.py` checks that both read the same Agents.
_REGISTRY_IMPORTED_SQL: Final[str] = (
    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_registry_documents'"
)
_REGISTRY_MARKER_SQL: Final[str] = (
    "SELECT 1 FROM host_registry_documents WHERE name = 'registry_import'"
)
_REGISTRY_ACTIVE_SQL: Final[str] = (
    "SELECT agent_uuid FROM host_agent_registry"
    " WHERE kind IN ('configured', 'managed') AND status = 'active' ORDER BY position"
)


class AgentRegistryMissingError(RuntimeError):
    """The home has neither an imported host.db registry nor a legacy host.json roster."""


def read_active_agent_ids(home: Path, config_path: Path) -> tuple[str, ...]:
    """The active local Agents: host.db's registry once imported, else a legacy host.json."""
    from base.db.sqlite.write import read_transaction

    database = home / "state" / "host.db"
    if database.is_file():
        with read_transaction(database, timeout_s=2.0) as conn:
            if (
                conn.execute(_REGISTRY_IMPORTED_SQL).fetchone() is not None
                and conn.execute(_REGISTRY_MARKER_SQL).fetchone() is not None
            ):
                rows = object_of(conn.execute(_REGISTRY_ACTIVE_SQL).fetchall)
                return tuple(_text_column(row) for row in _rows(rows))
    legacy = _legacy_active_agent_ids(config_path)
    if legacy is None:
        raise AgentRegistryMissingError(
            f"{database} has no Agent registry and {config_path} lists no agents;"
            " restore state/host.db or a host.json that lists them"
        )
    return legacy


def _rows(rows: object) -> list[object]:
    if not is_object_list(rows):
        raise TypeError("host_agent_registry returned no row list")
    return rows


def _text_column(row: object) -> str:
    if isinstance(row, tuple) and row and isinstance(row[0], str):
        return row[0]
    raise TypeError(f"host_agent_registry returned an invalid agent_uuid row: {row!r}")


def _legacy_active_agent_ids(config_path: Path) -> tuple[str, ...] | None:
    if not config_path.is_file():
        return None
    doc = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError(f"{config_path} is not a JSON object")
    raw_agents = doc.get("agents")
    if raw_agents is None:
        return None
    if not is_object_list(raw_agents):
        raise ValueError(f"{config_path} agents is not a list")
    ids: list[str] = []
    for entry in raw_agents:
        if is_object_dict(entry) and entry.get("activate", True):
            agent_id = entry.get("agent")
            if isinstance(agent_id, str) and agent_id:
                ids.append(agent_id)
    return tuple(ids)


def active_agent_dbs(home: Path, config_path: Path) -> list[Path]:
    agents_dir = home / "state" / "agents"
    if not agents_dir.is_dir():
        return []
    return sorted(
        candidate
        for agent_id in read_active_agent_ids(home, config_path)
        if (candidate := agents_dir / agent_id / "agent.db").is_file()
    )


def count_running_turns(home: Path, config_path: Path) -> int:
    from base.db.sqlite.write import read_transaction

    total = 0
    for db in active_agent_dbs(home, config_path):
        try:
            with read_transaction(db, timeout_s=2.0) as conn:
                row = object_of(
                    conn.execute(
                        "SELECT COUNT(*) FROM host_turns WHERE status = 'running'"
                    ).fetchone
                )
        except (OSError, SQLiteError):
            continue
        if (
            isinstance(row, tuple)
            and row
            and isinstance(row[0], int)
            and not isinstance(row[0], bool)
        ):
            total += row[0]
    return total


def read_configured_token_file(config_path: Path) -> str | None:
    """The host config's `local_token_file`, or the home's conventional token file."""
    if not config_path.is_file():
        return None
    try:
        doc = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    configured = doc.get("local_token_file") if is_object_dict(doc) else None
    if isinstance(configured, str) and configured:
        return configured
    return str(default_local_token_file(config_path.parent))


# domain-owner-ok: the pre-rename token file name, read only by the cutover that renames it
LEGACY_LOCAL_TOKEN_FILE_NAME: Final[str] = "owner-local.token"  # noqa: S105 - a file name


@dataclass(frozen=True, slots=True)
class TokenFileStep:
    """What a token-file cutover step did; it names paths only, never the token."""

    action: str
    token_file: str
    copied: bool = False
    config_updated: bool = False
    legacy_removed: bool = False


def running_host_local_endpoint(config_path: Path) -> tuple[int, Path]:
    """The running host's local listener port and bearer token file, from either `host.json` shape.

    A full legacy file names `port` and `local_token_file`; a shrunk bootstrap names them only to
    differ from their conventions in `base.host.host_bootstrap`. Before `migrate_local_token_file`
    has run, a home may still hold only the pre-rename token file, which a running older release
    reads. A malformed `port` raises instead of guessing.
    """
    doc = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError(f"{config_path} is not a JSON object")
    port = doc.get("port", DEFAULT_HOST_PORT)
    if type(port) is not int or not 0 < port < 65536:
        raise ValueError(f"{config_path} has an invalid local listener port")
    home = config_path.parent
    token_file = Path(read_configured_token_file(config_path) or default_local_token_file(home))
    legacy = home / LEGACY_LOCAL_TOKEN_FILE_NAME
    if "local_token_file" not in doc and not token_file.exists() and legacy.is_file():
        token_file = legacy
    return port, token_file


def migrate_local_token_file(home: Path, config_path: Path) -> TokenFileStep:
    """Copy the pre-rename token file to the conventional name and point `host.json` at it.

    Runs before activation and is idempotent. The old file stays, so a rollback to a release
    that still reads it works; `finalize_local_token_file` removes it after the health check.
    """
    legacy, target = home / LEGACY_LOCAL_TOKEN_FILE_NAME, default_local_token_file(home)
    copied = False
    if legacy.is_file() and not target.exists():
        write_bytes_atomic(target, legacy.read_bytes(), mode=0o600)
        copied = True
    elif legacy.is_file() and target.read_bytes() != legacy.read_bytes():
        raise ValueError(f"{target} differs from {legacy}; reconcile the two token files by hand")
    if not target.is_file():
        raise FileNotFoundError(f"no host-local token file at {target} or {legacy}")
    doc = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    if not is_object_dict(doc):
        raise ValueError(f"{config_path} is not a JSON object")
    configured = doc.get("local_token_file")
    updated = isinstance(configured, str) and Path(configured) == legacy
    if updated:
        doc["local_token_file"] = str(target)
        text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        write_bytes_atomic(config_path, text.encode(), mode=config_path.stat().st_mode & 0o777)
    return TokenFileStep("migrate", str(target), copied=copied, config_updated=updated)


def finalize_local_token_file(home: Path, config_path: Path) -> TokenFileStep:
    """Delete the pre-rename token file once the release that reads the new one is healthy."""
    legacy, target = home / LEGACY_LOCAL_TOKEN_FILE_NAME, default_local_token_file(home)
    configured = read_configured_token_file(config_path)
    if configured is not None and Path(configured) == legacy:
        raise ValueError(f"{config_path} still names {legacy}; run `host token-file migrate`")
    if not target.is_file():
        raise FileNotFoundError(f"no host-local token file at {target}")
    removed = legacy.is_file()
    if removed:
        if legacy.read_bytes() != target.read_bytes():
            raise ValueError(
                f"{target} differs from {legacy}; reconcile the two token files by hand"
            )
        legacy.unlink()
    return TokenFileStep("finalize", str(target), legacy_removed=removed)
