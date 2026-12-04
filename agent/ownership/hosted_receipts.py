# meiva:link agent/ownership/README.md

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from agent.ownership.lifecycle_plan import AppliedLifecycle, HarnessSwitch, lifecycle_kind
from base.db.protocols import AsyncConnectionLike
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation, RuntimeWriteLease


@dataclass
class LifecycleApplyAttempt:
    command_id: int | None = None
    after_commit: Callable[[], None] | None = None


def admission_receipt_payload(
    attempt_id: UUID, incarnation: RuntimeIncarnation
) -> dict[str, object]:
    payload: dict[str, object] = {
        "admission_attempt_id": str(attempt_id),
        "runtime_owner": str(incarnation.owner),
        "runtime_generation": str(incarnation.generation),
    }
    lease = incarnation.write_lease
    if lease is not None:
        payload.update(
            write_lease_id=str(lease.id),
            write_lease_machine=lease.machine,
            write_lease_harness=lease.harness,
            write_lease_epoch=lease.epoch,
            write_lease_session_id=lease.session_id,
            runtime_activation_version=lease.activation_version,
        )
    return payload


@dataclass(frozen=True)
class _AdmissionReceipt:
    generation: UUID
    lease_id: UUID | None
    machine: str
    harness: str
    epoch: int | None
    session_id: str | None
    activation_version: int


async def read_admission_receipt(
    conn: AsyncConnectionLike, agent_id: int, owner: UUID, attempt_id: UUID
) -> RuntimeIncarnation | None:
    async with conn.cursor(row_factory=class_row(_AdmissionReceipt)) as cur:
        _ = await cur.execute(
            "SELECT (attributes->>'runtime_generation')::uuid AS generation, "
            "(attributes->>'write_lease_id')::uuid AS lease_id, "
            "attributes->>'write_lease_machine' AS machine, "
            "attributes->>'write_lease_harness' AS harness, "
            "(attributes->>'write_lease_epoch')::int AS epoch, "
            "attributes->>'write_lease_session_id' AS session_id, "
            "(attributes->>'runtime_activation_version')::int AS activation_version "
            "FROM audit_events WHERE agent_id=%s AND event_name='status_change' "
            "AND attributes->>'runtime_owner'=%s AND attributes->>'admission_attempt_id'=%s",
            (agent_id, str(owner), str(attempt_id)),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    lease = None
    if row.lease_id is not None:
        lease = RuntimeWriteLease(
            row.lease_id,
            row.machine,
            row.harness,
            row.epoch,
            row.session_id,
            row.activation_version,
        )
    return RuntimeIncarnation(agent_id, row.generation, owner, lease)


def _release_identity(incarnation: RuntimeIncarnation) -> dict[str, str]:
    lease = incarnation.write_lease
    if lease is not None:
        return {"released_write_lease_id": str(lease.id)}
    return {
        "released_runtime_owner": str(incarnation.owner),
        "released_runtime_generation": str(incarnation.generation),
    }


async def record_lifecycle_receipt(
    conn: AsyncConnectionLike,
    command_id: int,
    incarnation: RuntimeIncarnation,
    applied: AppliedLifecycle,
) -> None:
    payload: dict[str, object] = {**_release_identity(incarnation)}
    payload["lifecycle_receipt"] = {
        "shell_cutoff": applied.shell_cutoff,
        "previous_harness": applied.switch.old if applied.switch else None,
        "target_harness": applied.switch.new if applied.switch else None,
    }
    _ = await conn.execute(
        "UPDATE inbound_messages SET payload=COALESCE(payload,'{}'::jsonb)||%s WHERE id=%s",
        (Jsonb(payload), command_id),
    )


async def record_lifecycle_failure(
    conn: AsyncConnectionLike,
    command_id: int,
    incarnation: RuntimeIncarnation,
    harness: str,
    reason: str,
) -> bool:
    payload = {
        **_release_identity(incarnation),
        "lifecycle_receipt": {"outcome": "failed", "failure_reason": reason},
    }
    result = await conn.execute(
        """
        UPDATE inbound_messages i
        SET status='done', payload=COALESCE(i.payload,'{}'::jsonb)||%s
        FROM agents_meta a
        WHERE i.id=%s AND i.agent_id=a.id AND a.id=%s AND i.status='claimed'
          AND i.kind='restart' AND a.harness=%s AND a.status='running'
          AND a.runtime_owner=%s AND a.runtime_generation=%s
          AND NOT EXISTS (
              SELECT 1 FROM inbound_messages older
              WHERE older.agent_id=i.agent_id AND older.id<i.id
                AND older.kind IN ('restart','terminate') AND older.status='claimed'
          )
        """,
        (
            Jsonb(payload),
            command_id,
            incarnation.agent_id,
            harness,
            incarnation.owner,
            incarnation.generation,
        ),
    )
    if result.rowcount != 1:
        return False
    lease = incarnation.write_lease
    logger.warning(
        "Harness switch failed for agent {}: {}",
        incarnation.agent_id,
        reason,
        event="runtime_harness_switch_failed",
        agent_id=incarnation.agent_id,
        epoch=lease.epoch if lease is not None else None,
        command_id=command_id,
        reason=reason,
    )
    return True


@dataclass(frozen=True)
class _LifecycleReceipt:
    kind: str
    shell_cutoff: int | None
    previous_harness: str | None
    target_harness: str | None
    failure_reason: str | None

    def applied(self, agent_id: int) -> AppliedLifecycle:
        switch = None
        if self.previous_harness is not None and self.target_harness is not None:
            switch = HarnessSwitch(self.previous_harness, self.target_harness)
        return AppliedLifecycle(
            lifecycle_kind(self.kind), agent_id, self.shell_cutoff, switch, self.failure_reason
        )


async def read_lifecycle_receipt(
    conn: AsyncConnectionLike,
    command_id: int,
    incarnation: RuntimeIncarnation,
) -> AppliedLifecycle | None:
    async with conn.cursor(row_factory=class_row(_LifecycleReceipt)) as cur:
        _ = await cur.execute(
            "SELECT kind, (payload->'lifecycle_receipt'->>'shell_cutoff')::bigint AS shell_cutoff, "
            "payload->'lifecycle_receipt'->>'previous_harness' AS previous_harness, "
            "payload->'lifecycle_receipt'->>'target_harness' AS target_harness, "
            "payload->'lifecycle_receipt'->>'failure_reason' AS failure_reason "
            "FROM inbound_messages WHERE id=%s AND agent_id=%s AND status='done' "
            "AND kind IN ('restart','terminate') "
            "AND payload ? 'lifecycle_receipt' AND payload @> %s",
            (command_id, incarnation.agent_id, Jsonb(_release_identity(incarnation))),
        )
        row = await cur.fetchone()
    return None if row is None else row.applied(incarnation.agent_id)
