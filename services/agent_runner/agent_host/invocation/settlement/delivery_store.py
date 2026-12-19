"""Durable delivery-batch membership in one Agent database.

A delivery sends every pending inbox row as one harness input under one deterministic key. The
key is derived from the ordered member inbox row ids; this table keeps that mapping so the
projection can attribute every member row to the turn that consumed the combined input and a
redelivery of the same rows reuses the same key. The tables are installed with the Agent inbox
schema in `base.agents.inbox.sqlite_store.install_inbox_schema`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from hashlib import sha256
from sqlite3 import Connection

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_turn_types import TurnObservation


def combined_input_key(inbox_ids: Sequence[int]) -> str:
    """The deterministic harness input key of one delivery batch."""
    members = tuple(inbox_ids)
    if not members:
        raise ValueError("A delivery batch needs at least one inbox row")
    for inbox_id in members:
        if type(inbox_id) is not int or inbox_id <= 0:
            raise ValueError("Delivery batch inbox ids must be positive integers")
    if len(set(members)) != len(members):
        raise ValueError("A delivery batch cannot list an inbox row twice")
    encoded = json.dumps(list(members), separators=(",", ":")).encode()
    return sha256(b"meiva.host-delivery-input.v1:" + encoded).hexdigest()


def expand_members(
    observation: TurnObservation,
    batches: Mapping[str, tuple[int, ...]],
    operations: Mapping[str, int],
) -> tuple[int, ...]:
    members: list[int] = []
    for key in observation.input_keys:
        found = batches.get(key)
        if found is None:
            inbox_id = operations.get(key)
            if inbox_id is None:
                continue
            found = (inbox_id,)
        for inbox_id in found:
            if inbox_id not in members:
                members.append(inbox_id)
    return tuple(members)


def record_delivery_interrupt(
    conn: Connection, reason_inbox_id: int, stopped_inbox_id: int | None
) -> None:
    if not conn.in_transaction:
        raise ValueError("A delivery interrupt result requires the current transaction")
    _ = conn.execute(
        "INSERT INTO host_delivery_interrupt_result (reason_inbox_id, stopped_inbox_id) "
        "VALUES (?, ?)",
        (reason_inbox_id, stopped_inbox_id),
    )


def read_delivery_interrupt(conn: Connection, reason_inbox_id: int) -> tuple[bool, int | None]:
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' "
            "AND name = 'host_delivery_interrupt_result'"
        ).fetchone()
        is None
    ):
        return False, None
    row = object_of(
        conn.execute(
            "SELECT stopped_inbox_id FROM host_delivery_interrupt_result WHERE reason_inbox_id = ?",
            (reason_inbox_id,),
        ).fetchone
    )
    if row is None:
        return False, None
    match row:
        case (None,):
            return True, None
        case (int() as stopped,):
            return True, stopped
        case _:
            raise ValueError("Malformed delivery interrupt result")


def record_delivery_batch(
    conn: Connection, input_key: str, inbox_ids: Sequence[int], *, created_at: str
) -> None:
    if not conn.in_transaction:
        raise ValueError("A delivery batch requires the current transaction")
    members = tuple(inbox_ids)
    if combined_input_key(members) != input_key:
        raise ValueError("A delivery batch key does not match its inbox rows")
    encoded = json.dumps(list(members), separators=(",", ":"))
    row = object_of(
        conn.execute(
            "SELECT inbox_ids FROM host_delivery_batch WHERE input_key = ?", (input_key,)
        ).fetchone
    )
    if row is not None:
        if row != (encoded,):
            raise ValueError("A delivery batch key names different inbox rows")
        return
    _ = conn.execute(
        "INSERT INTO host_delivery_batch (input_key, inbox_ids, created_at) VALUES (?, ?, ?)",
        (input_key, encoded, created_at),
    )


def read_delivery_batch(conn: Connection, input_key: str) -> tuple[int, ...] | None:
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_delivery_batch'"
        ).fetchone()
        is None
    ):
        return None
    row = object_of(
        conn.execute(
            "SELECT inbox_ids FROM host_delivery_batch WHERE input_key = ?", (input_key,)
        ).fetchone
    )
    if row is None:
        return None
    return _decode_members(row)


def read_delivery_batches(conn: Connection) -> dict[str, tuple[int, ...]]:
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_delivery_batch'"
        ).fetchone()
        is None
    ):
        return {}
    rows = object_sequence(
        conn.execute("SELECT input_key, inbox_ids FROM host_delivery_batch").fetchall()
    )
    batches: dict[str, tuple[int, ...]] = {}
    for row in rows:
        match row:
            case (str() as key, str() as raw):
                batches[key] = _decode_members((raw,))
            case _:
                raise ValueError("Malformed delivery batch row")
    return batches


def read_delivery_input_keys(conn: Connection) -> dict[str, int]:
    """The combined keys of all recorded batches, mapped to their first member's inbox id."""
    return {key: members[0] for key, members in read_delivery_batches(conn).items() if members}


def _decode_members(row: object) -> tuple[int, ...]:
    match row:
        case (str() as raw,):
            try:
                decoded = TypeAdapter(list[int]).validate_python(
                    object_of(json.loads, raw), strict=True
                )
            except ValueError as error:
                raise ValueError("Malformed delivery batch member list") from error
            if not all(item > 0 for item in decoded):
                raise ValueError("Malformed delivery batch member list")
            return tuple(decoded)
        case _:
            raise ValueError("Malformed delivery batch row")
