"""Durable delivery-batch membership in one Agent database.

A delivery sends every pending inbox row as one harness input under one deterministic key. The
key is derived from the owning agent UUID and the ordered member inbox row ids; this table keeps
that mapping so the projection can attribute every member row to the turn that consumed the
combined input and a redelivery of the same rows reuses the same key. The agent database schema
owns both delivery tables.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection
from uuid import UUID

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of, object_sequence
from mmhr.agent_host.invocation.projected_turn import TurnObservation


def _batch_members(inbox_ids: Sequence[int]) -> tuple[int, ...]:
    members = tuple(inbox_ids)
    if not members:
        raise ValueError("A delivery batch needs at least one inbox row")
    for inbox_id in members:
        if type(inbox_id) is not int or inbox_id <= 0:
            raise ValueError("Delivery batch inbox ids must be positive integers")
    if len(set(members)) != len(members):
        raise ValueError("A delivery batch cannot list an inbox row twice")
    return members


def _encode_members(members: tuple[int, ...]) -> bytes:
    return json.dumps(list(members), separators=(",", ":")).encode()


def combined_input_key(agent: UUID, inbox_ids: Sequence[int]) -> str:
    """The deterministic harness input key of one Agent's delivery batch."""
    encoded = _encode_members(_batch_members(inbox_ids))
    return sha256(f"meiva.host-delivery-input.v2:{agent}:".encode() + encoded).hexdigest()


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
                raise ValueError("Projected record input is missing from host_inbox")
            found = (inbox_id,)
        for inbox_id in found:
            if inbox_id not in members:
                members.append(inbox_id)
    if observation.origin == "input" and not members:
        raise ValueError("Projected record input is missing from host_inbox")
    if not set(members).issubset(operations.values()):
        raise ValueError("Projected delivery batch has unknown host_inbox members")
    return tuple(members)


def delivered_members(conn: Connection, observation: TurnObservation) -> tuple[int, ...]:
    """Resolve only the delivery batches and inbox rows named by this turn."""
    keys = json.dumps(observation.input_keys)
    batches = _decode_batches(
        object_sequence(
            conn.execute(
                "SELECT input_key, inbox_ids FROM host_delivery_batch "
                "WHERE input_key IN (SELECT value FROM json_each(?))",
                (keys,),
            ).fetchall()
        )
    )
    member_ids = json.dumps(tuple(inbox_id for batch in batches.values() for inbox_id in batch))
    rows = object_sequence(
        conn.execute(
            """
            SELECT inbox_operation_id, id FROM host_inbox
            WHERE inbox_operation_id IN (SELECT value FROM json_each(?))
               OR id IN (SELECT value FROM json_each(?))
            """,
            (keys, member_ids),
        ).fetchall()
    )
    operations: dict[str, int] = {}
    for row in rows:
        match row:
            case (str() as operation, int() as inbox_id):
                operations[operation] = inbox_id
            case _:
                raise ValueError("Malformed inbox operation row")
    return expand_members(observation, batches, operations)


def inbox_ids_by_input_key(conn: Connection, keys: Sequence[str]) -> dict[str, tuple[int, ...]]:
    """Resolve the batch at each input's position, including singly delivered inbox rows."""
    lookup = json.dumps(keys)
    return _decode_batches(
        object_sequence(
            conn.execute(
                """
                SELECT inbox_operation_id, json_array(id) FROM host_inbox
                WHERE inbox_operation_id IN (SELECT value FROM json_each(?))
                UNION ALL
                SELECT input_key, inbox_ids FROM host_delivery_batch
                WHERE input_key IN (SELECT value FROM json_each(?))
                """,
                (lookup, lookup),
            ).fetchall()
        )
    )


def resolve_members(conn: Connection, observation: TurnObservation) -> tuple[int, ...]:
    """The inbox rows this turn closes.

    A record can fold an input whose turn failed without a recorded end into the next turn. That
    input stays with the failed turn, unless every input of this one is already closed."""
    members = delivered_members(conn, observation)
    faulted = _closed_by_a_fault(conn, observation.turn_key, members)
    return tuple(item for item in members if item not in faulted) or members


def _closed_by_a_fault(conn: Connection, turn_key: str, members: tuple[int, ...]) -> frozenset[int]:
    rows = object_sequence(
        conn.execute(
            """
            SELECT i.inbox_id FROM host_projected_turn_inputs i
            JOIN host_projected_turns t ON t.turn_key = i.turn_key
            WHERE i.turn_key <> ?
                AND json_extract(t.result_json, '$.provider_turn_id') GLOB 'fault:*'
                AND i.inbox_id IN (SELECT value FROM json_each(?))
            """,
            (turn_key, json.dumps(members)),
        ).fetchall()
    )
    faulted: set[int] = set()
    for row in rows:
        match row:
            case (int() as inbox_id,):
                faulted.add(inbox_id)
            case _:
                raise ValueError("Malformed projected input row")
    return frozenset(faulted)


def record_delivery_interrupt(
    conn: Connection,
    reason_inbox_id: int,
    stopped_turn_id: str | None,
    stopped_inbox_id: int | None,
) -> None:
    if not conn.in_transaction:
        raise ValueError("A delivery interrupt result requires the current transaction")
    _ = conn.execute(
        "INSERT INTO host_delivery_interrupt_result "
        "(reason_inbox_id, stopped_turn_id, stopped_inbox_id) VALUES (?, ?, ?)",
        (reason_inbox_id, stopped_turn_id, stopped_inbox_id),
    )


def read_delivery_interrupt(
    conn: Connection, reason_inbox_id: int
) -> tuple[bool, str | None, int | None]:
    row = object_of(
        conn.execute(
            "SELECT stopped_turn_id, stopped_inbox_id FROM host_delivery_interrupt_result "
            "WHERE reason_inbox_id = ?",
            (reason_inbox_id,),
        ).fetchone
    )
    match row:
        case None:
            return False, None, None
        case ((None | str()) as turn_id, (None | int()) as inbox_id):
            return True, turn_id, inbox_id
        case _:
            raise ValueError("Malformed delivery interrupt result")


def record_delivery_batch(
    conn: Connection, input_key: str, inbox_ids: Sequence[int], *, agent: UUID, created_at: str
) -> None:
    if not conn.in_transaction:
        raise ValueError("A delivery batch requires the current transaction")
    members = tuple(inbox_ids)
    if combined_input_key(agent, members) != input_key:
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


def read_delivery_batches(conn: Connection) -> dict[str, tuple[int, ...]]:
    return _decode_batches(
        object_sequence(
            conn.execute("SELECT input_key, inbox_ids FROM host_delivery_batch").fetchall()
        )
    )


def delivery_keys_after(conn: Connection, opened_at: datetime) -> frozenset[str]:
    """Offers whose first durable write could have been handed to this session."""
    rows = object_sequence(
        conn.execute("SELECT input_key, created_at FROM host_delivery_batch").fetchall()
    )
    keys: set[str] = set()
    for row in rows:
        match row:
            case (str() as key, str() as at):
                if datetime.fromisoformat(at) > opened_at:
                    keys.add(key)
            case _:
                raise ValueError("Malformed delivery batch timestamp")
    return frozenset(keys)


def _decode_batches(rows: Sequence[object]) -> dict[str, tuple[int, ...]]:
    batches: dict[str, tuple[int, ...]] = {}
    for row in rows:
        match row:
            case (str() as key, str() as raw):
                batches[key] = _decode_members((raw,))
            case _:
                raise ValueError("Malformed delivery batch row")
    return batches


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
