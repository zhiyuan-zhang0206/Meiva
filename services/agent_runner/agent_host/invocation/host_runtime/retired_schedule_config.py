# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md
"""The schedule keys of `host.json` and the Agent registry that the schedule engine retired.

An older release configured machine schedules (`machine_schedules`) and per-Agent schedule
approval (`enable_schedules`, `schedule_script_digests`, `schedule_message_targets`) in the node
configuration. The engine keeps its schedules in `host.db` and `agent.db`, so those keys mean
nothing now. A configuration written by that release must keep loading, so the two models drop
exactly these keys when they validate; the host rewrites `host.json` and the registry bodies
without them on its first start (`strip_retired_schedule_config`), after the legacy import has
read `machine_schedules.workspace`. Preflight reads a configuration while the old release still
runs, so loading never writes.

This module is deleted, with the two validators that call it, once every host has started this
release.
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from pydantic import TypeAdapter

from base.host.atomic_io import write_text_atomic
from base.host.boundary.untyped import object_of

NODE_KEY: Final = "machine_schedules"
AGENT_KEYS: Final[tuple[str, ...]] = (
    "enable_schedules",
    "schedule_script_digests",
    "schedule_message_targets",
)
BACKUP_SUFFIX: Final = ".pre-schedule-import"

_OBJECT = TypeAdapter(dict[str, object])
_OBJECTS = TypeAdapter(list[dict[str, object]])
_ROWS = TypeAdapter(list[tuple[str, str]])


def without_agent_keys(entry: Mapping[str, object]) -> dict[str, object]:
    """An Agent entry object without the retired approval keys."""
    return {key: value for key, value in entry.items() if key not in AGENT_KEYS}


def without_retired_node_config(document: Mapping[str, object]) -> dict[str, object]:
    """A node configuration object without `machine_schedules` and the retired Agent keys."""
    kept = {key: value for key, value in document.items() if key != NODE_KEY}
    entries = kept.get("agents")
    if entries is not None:
        kept["agents"] = [without_agent_keys(entry) for entry in _OBJECTS.validate_python(entries)]
    return kept


def agent_entry_json(body: str) -> str:
    """A stored Agent entry as text without the retired approval keys, as stored when it has none."""
    entry = _OBJECT.validate_json(body)
    if not any(key in entry for key in AGENT_KEYS):
        return body
    return _OBJECT.dump_json(without_agent_keys(entry)).decode()


def node_config_json(raw: bytes) -> bytes:
    """A node configuration text without the retired keys, as given when it has none."""
    document = _OBJECT.validate_json(raw)
    kept = without_retired_node_config(document)
    return raw if kept == document else _OBJECT.dump_json(kept)


def legacy_schedule_workspace(raw: bytes) -> Path | None:
    """`machine_schedules.workspace` of a `host.json`, where the old release kept script state."""
    section = _OBJECT.validate_json(raw).get(NODE_KEY)
    if section is None:
        return None
    workspace = _OBJECT.validate_python(section).get("workspace")
    if not isinstance(workspace, str):
        raise TypeError("host.json machine_schedules.workspace must be a path")
    return Path(workspace)


def strip_host_json(path: Path) -> bool:
    """Rewrite `host.json` without the retired keys, keeping a copy; whether it changed."""
    raw = path.read_bytes()
    document = _OBJECT.validate_json(raw)
    kept = without_retired_node_config(document)
    if kept == document:
        return False
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if not backup.exists():
        _ = shutil.copy2(path, backup)
    body = _OBJECT.dump_json(kept, indent=2).decode() + "\n"
    write_text_atomic(path, body, encoding="utf-8", mode=0o600, sync_parent=True)
    return True


def strip_registry_entries(conn: sqlite3.Connection, *, recorded_at: str) -> int:
    """Drop the retired approval keys from every stored Agent entry; the rows changed."""
    rows = _ROWS.validate_python(
        object_of(conn.execute("SELECT agent_uuid, entry_json FROM host_agent_registry").fetchall),
        strict=True,
    )
    changed = 0
    for agent, body in rows:
        kept = agent_entry_json(body)
        if kept == body:
            continue
        _ = conn.execute(
            "UPDATE host_agent_registry SET entry_json = ?, updated_at = ? WHERE agent_uuid = ?",
            (kept, recorded_at, agent),
        )
        changed += 1
    return changed
