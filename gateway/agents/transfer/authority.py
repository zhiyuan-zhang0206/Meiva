# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from base.agents.incarnation.visibility import normalize_legacy_status
from base.db.transaction import ConnectionSource, write_transaction
from ops.agent_transfer import WorkspaceTransferConflictError
from ops.agent_transfer.results import (
    TransferResult,
    find_operation,
    lock_placement,
    read_result,
    require_no_claim,
    require_transfer_schema,
)
from ops.rpc_schemas.transfer import TransferAgentRequest


@dataclass(frozen=True)
class Operation:
    principal: str
    key: str
    digest: str

    @classmethod
    def of(
        cls, principal: str, agent_id: int, body: TransferAgentRequest, *, at: str | None = None
    ) -> Operation:
        args = body.model_dump(mode="json", exclude={"operation_key"})
        if at is not None:
            args["at"] = at
        digest = hashlib.sha256(
            json.dumps([agent_id, args], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return cls(principal, body.operation_key, digest)

    def lookup(self, pool: ConnectionSource) -> TransferResult | None:
        with pool.connection() as conn:
            require_transfer_schema(conn)
            return find_operation(conn, self.principal, self.key, self.digest)


def reserve_operation(
    pool: ConnectionSource,
    operation: Operation,
    *,
    agent_id: int,
    transfer_id: str,
    from_machine: str,
    to_machine: str,
    source_harness: str,
) -> TransferResult:
    with write_transaction(pool) as conn:
        placement = lock_placement(conn, agent_id)
        if old := find_operation(conn, operation.principal, operation.key, operation.digest):
            return old
        require_no_claim(conn, agent_id)
        if placement.machine != from_machine or placement.status not in {"idling", "terminated"}:
            raise WorkspaceTransferConflictError(
                "Agent placement or status changed before transfer"
            )
        if placement.workspace_generation:
            current = read_result(conn, placement.workspace_generation)
            if current is None or not current.launched:
                raise WorkspaceTransferConflictError("Agent's current transfer is still recovering")
        _ = normalize_legacy_status(conn, agent_id)
        conn.execute(
            "INSERT INTO runtime_transfer_results (transfer_id, principal, operation_key, "
            "request_digest, agent_id, from_machine, to_machine, source_harness, source_revision, "
            "source_generation, needs_seal) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (
                transfer_id,
                operation.principal,
                operation.key,
                operation.digest,
                agent_id,
                from_machine,
                to_machine,
                source_harness,
                placement.transfer_revision,
                placement.workspace_generation,
                True,
            ),
        )
        if result := find_operation(conn, operation.principal, operation.key, operation.digest):
            return result
        raise WorkspaceTransferConflictError("Another transfer has reserved this agent")
