from dataclasses import dataclass
from pathlib import Path
from typing import LiteralString
from uuid import UUID

from base.db.rows import query_all
from base.db.transaction import ConnectionSource, write_transaction
from base.lm.harness.antigravity.transcript.input_store import (
    InputBindingLocation,
    inputs_path,
    publish_input_locations,
)
from base.log import logger

READ_INPUT_LOCATIONS: LiteralString = """
    SELECT key,original_offset,current_offset,row_digest
    FROM runtime_record_input_bindings WHERE binding_id=%s
    ORDER BY original_offset,key
"""
ACK_INPUT_LOCATIONS: LiteralString = (
    "UPDATE runtime_record_input_bindings SET pending=false WHERE binding_id=%s AND pending"
)


@dataclass(frozen=True, slots=True)
class _PendingLedger:
    binding_id: UUID
    machine: str
    locator: str | None


class InputPublicationError(RuntimeError):
    pass


def _refuse_publication(agent_id: int, binding_id: UUID, reason: str) -> InputPublicationError:
    message = f"Antigravity input locations for binding {binding_id} remain unpublished: {reason}"
    logger.warning("{}", message, event="antigravity_input_binding_unproven", agent_id=agent_id)
    return InputPublicationError(message)


def report_revoked_input_locations(agent_id: int) -> None:
    logger.warning(
        "Antigravity input binding revoked after record repair could not prove its row",
        event="antigravity_input_binding_unproven",
        agent_id=agent_id,
    )


def flush_transfer_input_locations(pool: ConnectionSource, *, agent_id: int, machine: str) -> None:
    with write_transaction(pool) as conn:
        if conn.execute(
            "SELECT to_regclass('public.runtime_record_input_bindings') IS NOT NULL"
        ).fetchone() != (True,):
            return
        pending = query_all(
            conn,
            _PendingLedger,
            """
            SELECT b.binding_id,b.machine,w.locator
            FROM runtime_record_bindings b
            LEFT JOIN runtime_source_watermarks w
                ON w.binding_id=b.binding_id AND w.source_kind='record'
            WHERE b.agent_id=%s AND EXISTS (
                SELECT 1 FROM runtime_record_input_bindings i WHERE i.binding_id=b.binding_id AND i.pending
            ) ORDER BY b.binding_id FOR UPDATE OF b
            """,
            (agent_id,),
        )
        for binding in pending:
            if binding.machine != machine or binding.locator is None:
                raise _refuse_publication(
                    agent_id, binding.binding_id, "the binding has no local source locator"
                )
            locations = query_all(
                conn, InputBindingLocation, READ_INPUT_LOCATIONS, (binding.binding_id,)
            )
            try:
                revoked = publish_input_locations(inputs_path(Path(binding.locator)), locations)
            except (OSError, ValueError) as exc:
                raise _refuse_publication(agent_id, binding.binding_id, type(exc).__name__) from exc
            if revoked:
                report_revoked_input_locations(agent_id)
            _ = conn.execute(ACK_INPUT_LOCATIONS, (binding.binding_id,))
