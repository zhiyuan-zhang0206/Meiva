"""Which keys the record marks consumed, read straight from the database."""

from __future__ import annotations

from collections.abc import Sequence
from sqlite3 import Connection

from base.host.boundary.untyped import object_sequence
from meiva_harness.storage.record import input_uuid


def consumed_input_keys(conn: Connection, keys: Sequence[str]) -> frozenset[str]:
    """The subset of ``keys`` whose deterministic input uuid the record marks consumed."""
    rows = object_sequence(conn.execute("SELECT input_uuid FROM consumed_inputs").fetchall())
    consumed: set[str] = set()
    for row in rows:
        match row:
            case (str() as uid,):
                consumed.add(uid)
            case _:
                raise AssertionError(f"Expected (str,) row from consumed_inputs, got {row!r}")
    return frozenset(key for key in keys if input_uuid(key) in consumed)
