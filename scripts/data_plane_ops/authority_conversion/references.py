from __future__ import annotations

from typing import NamedTuple
from uuid import UUID

from scripts.data_plane_ops.authority_conversion.source import Row, RowKey, decode_json_object


class Rejection(NamedTuple):
    reason: str
    related_key: RowKey | None = None


def index_rows(rows: list[Row]) -> dict[RowKey, Row]:
    return {row.key: row for row in rows}


def _compact_boundary(row: Row) -> bool:
    metadata = row.value("metadata")
    if isinstance(metadata, str):
        try:
            metadata = decode_json_object(metadata.encode())
        except ValueError:
            return False
    return isinstance(metadata, dict) and metadata.get("compact_boundary") is True


def checkpoint_rejections(rows: list[Row]) -> dict[RowKey, Rejection]:
    index = index_rows(rows)
    earliest: dict[RowKey, str] = {}
    for row in rows:
        checkpoint_id = row.text("checkpoint_id")
        scope = row.key[:2]
        earliest[scope] = min(earliest.get(scope, checkpoint_id), checkpoint_id)
    rejections: dict[RowKey, Rejection] = {}
    for row in rows:
        parent = row.nullable_text("parent_checkpoint_id")
        if parent is None:
            continue
        scope = row.key[:2]
        parent_key = (*scope, parent)
        if parent_key in index and parent < row.text("checkpoint_id"):
            continue
        if parent_key in index:
            reason = "invalid_checkpoint_parent_order"
        elif _compact_boundary(row) and row.text("checkpoint_id") == earliest[scope]:
            reason = "compaction_anchor_requires_cold_read_proof"
        else:
            reason = "missing_checkpoint_parent"
        rejections[row.key] = Rejection(reason, parent_key)
    return rejections


def event_rejection(
    row: Row, *, bindings: dict[RowKey, Row], checkpoints: dict[RowKey, Row]
) -> Rejection | None:
    binding_id = row.nullable_text("binding_id")
    checkpoint_id = row.nullable_text("checkpoint_id")
    if binding_id is not None:
        binding_key = (str(UUID(binding_id)),)
        binding = bindings.get(binding_key)
        if binding is None or not binding.nullable_text("session_id"):
            return Rejection("missing_record_binding", binding_key)
        if binding.agent_id != row.agent_id or binding.integer("epoch", minimum=0) != row.integer(
            "epoch", minimum=0
        ):
            return Rejection("record_binding_scope_mismatch", binding_key)
    elif row.text("provenance") == "provider":
        return Rejection("missing_record_binding")
    if checkpoint_id is not None:
        checkpoint_key = (str(row.agent_id), "", checkpoint_id)
        if checkpoint_key not in checkpoints:
            return Rejection("missing_event_checkpoint", checkpoint_key)
    return None
