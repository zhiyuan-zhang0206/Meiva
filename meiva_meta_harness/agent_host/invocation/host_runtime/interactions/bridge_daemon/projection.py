"""The Host view of record and status facts sent by a paired Bridge."""

from sqlite3 import Connection

from base.api_contracts.external_bridge.wire import (
    BridgeArp,
    BridgeBinding,
    BridgeEvent,
    BridgeProjection,
    BridgeProjectionReset,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence


def read_projection_page(
    conn: Connection,
    binding_id: str,
    generation: int,
    *,
    through: int | None,
    limit: int,
) -> list[BridgeProjection]:
    rows = conn.execute(
        """
        SELECT payload FROM host_bridge_projection
        WHERE binding_id = ? AND generation = ? AND position <= ?
        ORDER BY position DESC LIMIT ?
        """,
        (binding_id, generation, MAX_SEQ if through is None else through, limit),
    )
    projections: list[BridgeProjection] = []
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as payload,):
                projections.append(BridgeProjection.model_validate_json(payload))
            case _:
                raise ValueError("Malformed Bridge projection row")
    return projections


def read_projection_high_watermark(conn: Connection, binding_id: str, generation: int) -> int:
    row = object_of(
        conn.execute(
            "SELECT COALESCE(MAX(position), 0) FROM host_bridge_projection "
            "WHERE binding_id = ? AND generation = ?",
            (binding_id, generation),
        ).fetchone
    )
    match row:
        case (int() as watermark,):
            return watermark
        case _:
            raise ValueError("Malformed Bridge projection watermark")


def read_projection_epoch(conn: Connection, binding_id: str, generation: int) -> int:
    row = object_of(
        conn.execute(
            "SELECT seq FROM host_bridge_projection_epoch WHERE binding_id = ? AND generation = ?",
            (binding_id, generation),
        ).fetchone
    )
    match row:
        case None:
            return 0
        case (int() as seq,):
            return seq
        case _:
            raise ValueError("Malformed Bridge projection epoch")


def read_projected_status(conn: Connection, binding_id: str, generation: int) -> AttachedRunStatus:
    row = object_of(
        conn.execute(
            "SELECT status FROM host_bridge_status WHERE binding_id = ? AND generation = ?",
            (binding_id, generation),
        ).fetchone
    )
    match row:
        case None:
            return "unavailable"
        case ("running",):
            return "running"
        case ("idle",):
            return "idle"
        case ("unavailable",):
            return "unavailable"
        case _:
            raise ValueError("Malformed Bridge status row")


def _put_item(conn: Connection, binding: BridgeBinding, item: BridgeProjection) -> None:
    key = (binding.binding_id, binding.generation, item.provider_turn_id, item.provider_item_id)
    stored = object_of(
        conn.execute(
            """
            INSERT INTO host_bridge_projection
              (binding_id, generation, provider_turn_id, provider_item_id, position, payload)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(binding_id, generation, provider_turn_id, provider_item_id)
            DO UPDATE SET payload = excluded.payload WHERE excluded.position = position
            RETURNING position
            """,
            (*key, item.position, item.model_dump_json()),
        ).fetchone
    )
    if stored is None:
        raise ValueError("Bridge projection item moved without a projection reset")


def apply_projection(conn: Connection, binding: BridgeBinding, event: BridgeEvent) -> None:
    key = (binding.binding_id, binding.generation)
    match event.payload:
        case BridgeArp():
            pass
        case BridgeProjection() as item:
            _put_item(conn, binding, item)
        case BridgeProjectionReset():
            _ = conn.execute(
                "DELETE FROM host_bridge_projection WHERE binding_id = ? AND generation = ?", key
            )
            _ = conn.execute(
                """
                INSERT INTO host_bridge_projection_epoch (binding_id, generation, seq)
                VALUES (?, ?, ?) ON CONFLICT(binding_id, generation)
                DO UPDATE SET seq = excluded.seq
                """,
                (*key, event.seq),
            )
        case BridgeStatus(status=status):
            _ = conn.execute(
                """
                INSERT INTO host_bridge_status (binding_id, generation, status)
                VALUES (?, ?, ?) ON CONFLICT(binding_id, generation)
                DO UPDATE SET status = excluded.status
                """,
                (*key, status),
            )
