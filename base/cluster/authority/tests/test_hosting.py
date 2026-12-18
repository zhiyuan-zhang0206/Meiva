"""Hosting comes from the current registry."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from uuid import UUID

from base.cluster.authority.hosting import Hosting, read_hosting

_LOCAL = UUID("0190a000-0000-7000-8000-0000000000a1")
_ROUTE = UUID("0190a000-0000-7000-8000-0000000000b2")
_REGISTRY = """
    CREATE TABLE host_agent_registry (
        agent_uuid TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        host_node TEXT
    ) STRICT
"""


def test_reads_hosting_from_the_registry(tmp_path: Path) -> None:
    with sqlite3.connect(tmp_path / "host.db") as conn:
        _ = conn.execute(_REGISTRY)
        _ = conn.execute(
            "INSERT INTO host_agent_registry VALUES (?, 'active', 'air'), (?, 'remote', 'mini')",
            (str(_LOCAL), str(_ROUTE)),
        )

        assert read_hosting(conn, (_LOCAL, _ROUTE)) == {
            _LOCAL: Hosting("air", active=True),
            _ROUTE: Hosting("mini", active=False),
        }
