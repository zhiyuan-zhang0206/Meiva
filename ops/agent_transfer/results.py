# meiva:link gateway/agents/docs/agent-transfer.md

import hashlib
import json
from dataclasses import dataclass
from typing import Literal, LiteralString

import psycopg
from psycopg import sql
from pydantic import TypeAdapter

from base.db.rows import query_one
from base.db.transaction import ConnectionSource, write_transaction
from base.deploy.schema.forward_apply import verify_forward_contract
from base.deploy.schema.forward_markers import FORWARD_MIGRATIONS, RUNTIME_TRANSFER_MARKER
from base.deploy.schema.migration_errors import MigrationFailed
from base.host.boundary.json_values import is_object_dict
from ops.agent_transfer.errors import WorkspaceTransferConflictError
from ops.rpc_schemas.transfer import HistoricalRecordMove, TransferAgentResponse


@dataclass(frozen=True)
class Placement:
    machine: str
    status: str
    transfer_revision: int
    workspace_generation: str | None
    session_index: int


@dataclass(frozen=True)
class TransferResult:
    transfer_id: str
    request_digest: str
    agent_id: int
    from_machine: str
    to_machine: str
    source_harness: str
    source_revision: int
    source_generation: str | None
    expected_target_generation: str | None
    needs_seal: bool
    sealed: bool
    killed_shells: list[int]
    target_has_workspace: bool | None
    target_prepared: bool
    state: Literal["PREPARED", "ABORTED", "COMMITTED"]
    source_cut: int | None
    source_digest: str | None
    staging_digest: str | None
    receipt: object
    harnesses: list[str]
    ready: bool
    launched: bool
    action: str | None
    action_generation: str | None

    def on_source(self, placement: Placement) -> bool:
        return (
            placement.machine == self.from_machine
            and placement.transfer_revision == self.source_revision
            and placement.workspace_generation == self.source_generation
        )

    def on_target(self, placement: Placement) -> bool:
        return (
            placement.machine == self.to_machine
            and placement.transfer_revision == self.source_revision + 1
            and placement.workspace_generation == self.transfer_id
        )

    def bound_staging_digest(self) -> str:
        envelope = (
            "workspace-bundle-v1:path-relocation-v1",
            self.transfer_id,
            self.agent_id,
            self.from_machine,
            self.to_machine,
            self.source_revision,
            self.source_generation,
            self.expected_target_generation,
            self.target_has_workspace,
            self.source_cut,
            self.source_digest,
        )
        return hashlib.sha256(json.dumps(envelope, separators=(",", ":")).encode()).hexdigest()

    def response(self) -> TransferAgentResponse:
        receipt = self.receipt
        if is_object_dict(receipt):
            receipt = {key: value for key, value in receipt.items() if key != "historical_moves"}
        return TransferAgentResponse.model_validate(receipt)

    def historical_moves(self) -> list[HistoricalRecordMove]:
        receipt = self.receipt
        if not is_object_dict(receipt):
            return []
        return TypeAdapter(list[HistoricalRecordMove]).validate_python(
            receipt.get("historical_moves", [])
        )


_RESULT_COLUMNS: LiteralString = (
    "transfer_id, request_digest, agent_id, from_machine, to_machine, source_harness, source_revision, "
    "source_generation, expected_target_generation, needs_seal, sealed, killed_shells, "
    "target_has_workspace, target_prepared, state, source_cut, "
    "source_digest, staging_digest, receipt, harnesses, ready, launched, action, action_generation"
)


def require_transfer_schema(conn: psycopg.Connection) -> None:
    if (
        conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name = %s", (RUNTIME_TRANSFER_MARKER,)
        ).fetchone()
        is None
    ):
        raise TransferSchemaUnavailableError(
            "Transfer requires the runtime-transfer-fence schema marker"
        )

    marker = next(entry for entry in FORWARD_MIGRATIONS if entry.name == RUNTIME_TRANSFER_MARKER)
    try:
        verify_forward_contract(conn, marker)
    except MigrationFailed as exc:
        raise TransferSchemaUnavailableError("Transfer marker failed schema verification") from exc


class TransferSchemaUnavailableError(WorkspaceTransferConflictError):
    pass


def read_result(conn: psycopg.Connection, transfer_id: str) -> TransferResult | None:
    return query_one(
        conn,
        TransferResult,
        sql.SQL("SELECT {} FROM runtime_transfer_results WHERE transfer_id = %s").format(
            sql.SQL(_RESULT_COLUMNS)
        ),
        (transfer_id,),
    )


def find_operation(
    conn: psycopg.Connection, principal: str, operation_key: str, digest: str
) -> TransferResult | None:
    result = query_one(
        conn,
        TransferResult,
        sql.SQL(
            "SELECT {} FROM runtime_transfer_results WHERE principal = %s AND operation_key = %s"
        ).format(sql.SQL(_RESULT_COLUMNS)),
        (principal, operation_key),
    )
    if result is not None and result.request_digest != digest:
        raise WorkspaceTransferConflictError(
            "Operation key identifies a different transfer request"
        )
    return result


def lock_placement(conn: psycopg.Connection, agent_id: int) -> Placement:
    placement = query_one(
        conn,
        Placement,
        "SELECT machine, status, transfer_revision, workspace_generation, session_index "
        "FROM agents_meta WHERE id = %s FOR UPDATE",
        (agent_id,),
    )
    if placement is None:
        raise WorkspaceTransferConflictError(f"Agent {agent_id} does not exist")
    return placement


def require_result(conn: psycopg.Connection, transfer_id: str, agent_id: int) -> TransferResult:
    result = read_result(conn, transfer_id)
    if result is None or result.agent_id != agent_id:
        raise WorkspaceTransferConflictError("Unknown transfer for this agent")
    return result


def require_no_claim(conn: psycopg.Connection, agent_id: int) -> None:
    if (
        conn.execute(
            "SELECT 1 FROM runtime_transfer_results WHERE agent_id = %s AND action IS NOT NULL",
            (agent_id,),
        ).fetchone()
        is not None
    ):
        raise WorkspaceTransferConflictError("A transfer action is still in progress")


def abort_or_read(pool: ConnectionSource, *, agent_id: int, transfer_id: str) -> TransferResult:
    with write_transaction(pool) as conn:
        placement = lock_placement(conn, agent_id)
        result = require_result(conn, transfer_id, agent_id)
        if result.state == "PREPARED":
            if not result.on_source(placement):
                raise WorkspaceTransferConflictError(
                    "Prepared transfer has a stale source placement"
                )
            require_no_claim(conn, agent_id)
            conn.execute(
                "UPDATE runtime_transfer_results SET state = 'ABORTED' "
                "WHERE transfer_id = %s AND state = 'PREPARED'",
                (transfer_id,),
            )
            result = require_result(conn, transfer_id, agent_id)
        return result
