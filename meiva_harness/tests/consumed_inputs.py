"""Which keys the record marks consumed, read straight from the database."""

from __future__ import annotations

from collections.abc import Sequence
from sqlite3 import Connection

from meiva_harness.storage.record import input_uuid


def consumed_input_keys(conn: Connection, keys: Sequence[str]) -> frozenset[str]:
    """The subset of ``keys`` whose deterministic input uuid the record marks consumed."""
    consumed = {row[0] for row in conn.execute("SELECT input_uuid FROM consumed_inputs")}
    return frozenset(key for key in keys if input_uuid(key) in consumed)
