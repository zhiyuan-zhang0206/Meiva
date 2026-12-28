"""DDL fragments shared by more than one SQLite database schema owner."""

from __future__ import annotations

from typing import Final

SCHEDULES_DDL: Final[str] = """
CREATE TABLE schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('at', 'cron', 'every')),
    run_at TEXT,
    cron_expr TEXT,
    interval_seconds INTEGER CHECK (interval_seconds IS NULL OR interval_seconds >= 30),
    timezone TEXT NOT NULL CHECK (length(timezone) > 0),
    action TEXT NOT NULL CHECK (action IN ('message', 'script')),
    target_agent_uuid TEXT,
    message TEXT,
    script_ref TEXT,
    script_text TEXT,
    created_by TEXT,
    timeout_seconds INTEGER NOT NULL CHECK (timeout_seconds > 0),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    next_fire_at TEXT,
    last_fired_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((trigger_kind = 'at') = (run_at IS NOT NULL)),
    CHECK ((trigger_kind = 'cron') = (cron_expr IS NOT NULL)),
    CHECK ((trigger_kind = 'every') = (interval_seconds IS NOT NULL)),
    CHECK ((action = 'message') = (message IS NOT NULL AND target_agent_uuid IS NOT NULL)),
    CHECK ((action = 'script') = (script_ref IS NOT NULL OR script_text IS NOT NULL)),
    CHECK (script_ref IS NULL OR (script_text IS NULL AND script_ref LIKE 'builtin:%')),
    CHECK (enabled = (next_fire_at IS NOT NULL))
) STRICT;
"""
