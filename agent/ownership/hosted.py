from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from loguru import logger
from psycopg import OperationalError
from psycopg.errors import LockNotAvailable

from agent.ownership.audit_payloads import (
    admitted_payload,
    settled_payload,
)
from agent.ownership.hosted_lifecycle_preparation import (
    LifecycleCommand,
    prepare_claimed_lifecycle,
)
from agent.ownership.hosted_lifecycle_preparation import (
    PreparedHarnessSwitch as PreparedHarnessSwitch,
)
from agent.ownership.hosted_lifecycle_preparation import (
    PrepareLifecycle as PrepareLifecycle,
)
from agent.ownership.hosted_receipts import LifecycleApplyAttempt as LifecycleApplyAttempt
from agent.ownership.hosted_receipts import (
    admission_receipt_payload,
    read_admission_receipt,
    read_lifecycle_receipt,
    record_lifecycle_failure,
    record_lifecycle_receipt,
)
from agent.ownership.inbound import (
    LegacyClaims,
    close_admitted_native_inbounds,
    has_unsent_restart_continuation,
    queue_restart_note,
)
from agent.ownership.lifecycle_plan import (
    AppliedLifecycle as AppliedLifecycle,
)
from agent.ownership.lifecycle_plan import (
    HarnessSwitch as HarnessSwitch,
)
from agent.ownership.lifecycle_plan import (
    LifecycleKind as LifecycleKind,
)
from agent.ownership.lifecycle_plan import (
    RestartInputs,
    StampedTurn,
    restart_apply,
    turn_close,
)
from agent.ownership.lifecycle_plan import (
    TurnFatalStamp as TurnFatalStamp,
)
from agent.ownership.lifecycle_plan import (
    TurnSettlement as TurnSettlement,
)
from agent.ownership.runtime_stream import AdmittedRecordChangedError as AdmittedRecordChangedError
from agent.ownership.runtime_stream import PreparedRecordActivation as PreparedRecordActivation
from agent.ownership.runtime_stream import (
    ResidentAdmissionNeedsPreflightError as ResidentAdmissionNeedsPreflightError,
)
from agent.ownership.runtime_stream import activate_admitted_stream, verify_prepared_record
from agent.ownership.transfer_admission import lock_launchable_placement, lock_local_placement
from base.agents.epochs.model import RecordExtentReader, SwitchExtents
from base.agents.incarnation.lifecycle_commands import pending_wake_inbound
from base.agents.incarnation.write_lease import (
    LockedOwner,
    lease_schema_applied,
    lock_owner,
    lock_runtime_writer,
    matches_runtime_writer,
    read_write_lease,
)
from base.agents.messages.inbound import external_claim_matches_active_epoch
from base.agents.recovery.breaker import admit_pending_wake_locked
from base.agents.runtime_events.boundaries import append_execution_fault_locked
from base.api_contracts.agent_contract import AgentStatus, Harness
from base.api_contracts.runtime_event import EXECUTION_FAULT_REASON
from base.db.protocols import AsyncConnectionLike, AsyncPool, DatabaseLike
from base.db.rows import aquery_one
from base.db.transaction import AsyncConnectionSource, async_write_transaction
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus
from base.events.live.projection import TimelineHead
from base.lm.harness import sanitize_error_text
from base.native_process.runtime_incarnation import (
    HOSTED_WRITE_ACTIVATION_VERSION,
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)
from base.telemetry import Event, emit_prepared
from base.telemetry.audit_events import prepare_event_log, record_audit_async


async def _should_continue_restart(
    conn: AsyncConnectionLike,
    agent_id: int,
    command: LifecycleCommand,
    stored_harness: str,
    *,
    resume_turn: bool,
) -> bool:
    if command.transition is not None and command.transition.target_harness != stored_harness:
        return False
    return resume_turn or await has_unsent_restart_continuation(conn, agent_id)


async def _apply_restart_command(
    conn: AsyncConnectionLike,
    incarnation: RuntimeIncarnation,
    command: LifecycleCommand,
    *,
    resume_turn: bool,
    stored_harness: str,
    preparation: PreparedHarnessSwitch,
) -> HarnessSwitch | None:
    from base.agents.recovery.breaker import (
        clear_permanent_reject_halt,
        is_operator_recovery_source,
    )

    continuing_turn = await _should_continue_restart(
        conn, incarnation.agent_id, command, stored_harness, resume_turn=resume_turn
    )
    plan = restart_apply(
        incarnation.agent_id,
        RestartInputs(
            source=command.source,
            message=command.content or None,
            resume_turn=resume_turn or continuing_turn,
            transition=command.transition,
        ),
        stored_harness=stored_harness,
        extents=preparation.extents,
    )
    if command.transition is None and plan.note is not None and command.fast_ack_note is not None:
        plan = replace(
            plan,
            note=replace(
                plan.note,
                content=f"{plan.note.content}\n\n{command.fast_ack_note}",
            ),
        )
    for sql, params in plan.statements:
        await conn.execute(sql, params)
    if plan.switches_harness and preparation.commit is not None:
        await preparation.commit(conn)
    await conn.execute(
        "UPDATE agents_meta SET status='idling',runtime_generation=NULL,"
        "runtime_owner=NULL WHERE id=%s",
        (incarnation.agent_id,),
    )
    if is_operator_recovery_source(command.source, incarnation.agent_id):
        async with conn.cursor() as cur:
            await clear_permanent_reject_halt(cur, incarnation.agent_id)
    # meiva:note
    # The release marker is the maintenance drain's proof that this restart
    # executed, as opposed to being closed as failed or superseded.
    await conn.execute(
        "UPDATE inbound_messages SET status='done',"
        "payload=COALESCE(payload,'{}'::jsonb)||jsonb_build_object('lifecycle_release',true) "
        "WHERE id=%s",
        (command.id,),
    )
    if plan.note is not None:
        await queue_restart_note(
            conn, incarnation.agent_id, plan.note, continuing_turn=continuing_turn
        )
    if plan.switches_harness and command.transition is not None:
        return HarnessSwitch(stored_harness, command.transition.target_harness)
    return None


async def _apply_lifecycle_locked(
    conn: AsyncConnectionLike,
    incarnation: RuntimeIncarnation,
    *,
    resume_turn: bool,
    check_extents: bool,
    sampled: tuple[LifecycleCommand, str, PreparedHarnessSwitch] | None,
    command_id: int | None,
) -> tuple[int, AppliedLifecycle] | None:
    try:
        row = await lock_runtime_writer(conn, incarnation)
    except StaleIncarnationError:
        return None
    cursor = await conn.execute(
        "SELECT id,kind,source,content,payload FROM inbound_messages WHERE agent_id=%s "
        "AND kind='restart' AND status='claimed' "
        "ORDER BY id LIMIT 1 FOR UPDATE",
        (incarnation.agent_id,),
    )
    claimed = await cursor.fetchone()
    if claimed is None:
        return None
    command = LifecycleCommand.from_row(claimed)
    if command_id is not None and command.id != command_id:
        return None
    preparation = PreparedHarnessSwitch(SwitchExtents())
    if check_extents:
        if sampled is None or sampled[:2] != (command, row.harness):
            return None
        preparation = sampled[2]
    await close_admitted_native_inbounds(conn, incarnation, "fenced", "aborted")
    switch = await _apply_restart_command(
        conn,
        incarnation,
        command,
        resume_turn=resume_turn,
        stored_harness=row.harness,
        preparation=preparation,
    )
    applied = AppliedLifecycle(kind="restart", agent_id=incarnation.agent_id, switch=switch)
    await record_lifecycle_receipt(conn, command.id, incarnation, applied)
    return command.id, applied


async def _apply_prepared_lifecycle(
    conn: AsyncConnectionLike,
    incarnation: RuntimeIncarnation,
    attempt: LifecycleApplyAttempt,
    *,
    resume_turn: bool,
    check_extents: bool,
    sampled: tuple[LifecycleCommand, str, PreparedHarnessSwitch] | None,
) -> tuple[int, AppliedLifecycle] | None:
    if sampled is not None and (timeout := sampled[2].lock_timeout) is not None:
        _ = await conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{timeout:g}s",))
    command_id = attempt.command_id
    if command_id is not None:
        receipt = await read_lifecycle_receipt(conn, command_id, incarnation)
        if receipt is not None:
            return command_id, receipt
    if sampled is not None and (reason := sampled[2].failure) is not None:
        command, source, _ = sampled
        if await record_lifecycle_failure(conn, command.id, incarnation, source, reason):
            attempt.command_id = command.id
            return command.id, AppliedLifecycle("restart", incarnation.agent_id, failure=reason)
        return None
    prepared = await _apply_lifecycle_locked(
        conn,
        incarnation,
        resume_turn=resume_turn,
        check_extents=check_extents,
        sampled=sampled,
        command_id=command_id,
    )
    if prepared is not None:
        attempt.command_id = prepared[0]
        attempt.after_commit = sampled[2].after_commit if sampled is not None else None
    return prepared


async def apply_hosted_lifecycle(
    pool: AsyncPool,
    incarnation: RuntimeIncarnation,
    *,
    resume_turn: bool,
    read_extent: RecordExtentReader | None = None,
    command_id: int | None = None,
    attempt: LifecycleApplyAttempt | None = None,
    prepare: PrepareLifecycle | None = None,
) -> AppliedLifecycle | None:
    attempt = attempt if attempt is not None else LifecycleApplyAttempt(command_id)
    command_id = attempt.command_id
    sampled = await prepare_claimed_lifecycle(
        pool, incarnation.agent_id, read_extent, command_id, prepare
    )
    prepared: tuple[int, AppliedLifecycle] | None = None
    try:
        async with async_write_transaction(pool) as conn:
            prepared = await _apply_prepared_lifecycle(
                conn,
                incarnation,
                attempt,
                resume_turn=resume_turn,
                check_extents=read_extent is not None or prepare is not None,
                sampled=sampled,
            )
    except LockNotAvailable:
        if sampled is None or sampled[2].lock_timeout is None:
            raise
        command, source, _ = sampled
        rejection = PreparedHarnessSwitch(
            SwitchExtents(),
            failure="the final harness switch transaction reached its lock deadline",
        )
        async with async_write_transaction(pool) as conn:
            prepared = await _apply_prepared_lifecycle(
                conn,
                incarnation,
                attempt,
                resume_turn=False,
                check_extents=True,
                sampled=(command, source, rejection),
            )
    except OperationalError:
        if prepared is None:
            raise
        async with async_write_transaction(pool) as conn:
            receipt = await read_lifecycle_receipt(conn, prepared[0], incarnation)
        if receipt is None:
            raise
        prepared = prepared[0], receipt
    after_commit, attempt.after_commit = attempt.after_commit, None
    if prepared is None:
        return None
    if after_commit is not None and prepared[1].switch is not None:
        after_commit()
    return prepared[1]


async def admit_hosted_runtime(
    pool: AsyncPool,
    agent_id: int,
    machine: str,
    owner: UUID,
    *,
    db: DatabaseLike,
    home: Path | None = None,
    resident: RuntimeIncarnation | None = None,
    admission_attempt_id: UUID | None = None,
    check_receipt: bool = True,
    prepared_record: PreparedRecordActivation | None = None,
    require_active_resident: bool = False,
) -> RuntimeIncarnation | None:
    _ = db
    prepared: tuple[UUID, RuntimeIncarnation, Event] | None = None
    with ExitStack() as local:
        try:
            placement = await lock_local_placement(local, home, agent_id)
        except BlockingIOError:
            if admission_attempt_id is not None and check_receipt:
                raise
            return None
        await verify_prepared_record(prepared_record)
        try:
            async with async_write_transaction(pool) as conn:
                if await lock_launchable_placement(conn, agent_id, machine, placement) is None:
                    return None
                row = await lock_owner(conn, agent_id)
                if admission_attempt_id is not None and check_receipt:
                    receipt = await read_admission_receipt(
                        conn, agent_id, owner, admission_attempt_id
                    )
                    if receipt is not None:
                        return receipt
                if row is None:
                    return None
                prepared = await _admit_locked(
                    conn,
                    agent_id,
                    owner,
                    row,
                    resident,
                    admission_attempt_id,
                    prepared_record,
                    require_active_resident=require_active_resident,
                )
        except OperationalError:
            if prepared is None:
                raise
            async with async_write_transaction(pool) as conn:
                if await lock_launchable_placement(conn, agent_id, machine, placement) is None:
                    return None
                receipt = await read_admission_receipt(conn, agent_id, owner, prepared[0])
            if receipt is None:
                raise
            prepared = prepared[0], receipt, prepared[2]
    if prepared is None:
        return None
    _, incarnation, event = prepared
    emit_prepared(event)
    logger.info(
        "hosted runtime admitted", agent_id=agent_id, generation=str(incarnation.generation)
    )
    return incarnation


async def admit_record_writer(
    pool: AsyncPool,
    agent_id: int,
    machine: str,
    owner: UUID,
    *,
    home: Path,
) -> RuntimeIncarnation | None:
    """Fence recovery writes for an idle agent without admitting a turn."""
    with ExitStack() as local:
        try:
            placement = await lock_local_placement(local, home, agent_id)
        except BlockingIOError:
            return None
        async with async_write_transaction(pool) as conn:
            if await lock_launchable_placement(conn, agent_id, machine, placement) != "idling":
                return None
            row = await lock_owner(conn, agent_id)
            if row is None:
                return None
            generation = row.generation if row.owner == owner else None
            if (
                generation is not None
                and row.lease_id is not None
                and row.activation_version == HOSTED_WRITE_ACTIVATION_VERSION
            ):
                lease = await read_write_lease(
                    conn, agent_id, row, row.lease_id, HOSTED_WRITE_ACTIVATION_VERSION
                )
                return RuntimeIncarnation(agent_id, generation, owner, lease)
            if generation is None:
                updated = await (
                    await conn.execute(
                        "UPDATE agents_meta SET runtime_owner=%s, runtime_generation=gen_random_uuid() "
                        "WHERE id=%s RETURNING runtime_generation",
                        (owner, agent_id),
                    )
                ).fetchone()
                if updated is None or not isinstance(updated[0], UUID):
                    raise TypeError("record writer admission did not return a generation")
                generation = updated[0]
            lease = await _grant_write_lease(conn, agent_id, owner, row, None)
            return RuntimeIncarnation(agent_id, generation, owner, lease)


async def _has_admissible_work(conn: AsyncConnectionLike, agent_id: int, *, native: bool) -> bool:
    row = await (
        await conn.execute(
            "SELECT EXISTS (SELECT 1 FROM inbound_messages m "  # noqa: S608
            "WHERE m.agent_id = %s AND "
            f"(({pending_wake_inbound('m')}) OR (m.status = 'claimed' AND "
            "((%s AND m.payload->>'native_claim_lease' IS NOT NULL) "
            f"OR {external_claim_matches_active_epoch('m')}))))",
            (agent_id, native),
        )
    ).fetchone()
    return row == (True,)


async def _admit_locked(
    conn: AsyncConnectionLike,
    agent_id: int,
    owner: UUID,
    row: LockedOwner,
    resident: RuntimeIncarnation | None,
    admission_attempt_id: UUID | None,
    prepared_record: PreparedRecordActivation | None,
    *,
    require_active_resident: bool,
) -> tuple[UUID, RuntimeIncarnation, Event] | None:
    if not await _has_admissible_work(conn, agent_id, native=row.harness == "meiva"):
        return None
    if not await admit_pending_wake_locked(conn, agent_id):
        return None
    claimed = await (
        await conn.execute(
            "UPDATE agents_meta m SET status='running', runtime_owner=%s, "
            "runtime_generation = CASE WHEN m.runtime_owner = %s "
            "AND m.runtime_generation IS NOT NULL "
            "THEN m.runtime_generation ELSE gen_random_uuid() END, "
            "last_admission_at = clock_timestamp(), "
            "last_launch_failure_reason = NULL, last_launch_failure_at = NULL, "
            "harness_exit_code = NULL, harness_exit_at = NULL "
            "WHERE m.id = %s RETURNING m.runtime_generation, COALESCE(%s::uuid, gen_random_uuid())",
            (owner, owner, agent_id, admission_attempt_id),
        )
    ).fetchone()
    if claimed is None or not isinstance(claimed[0], UUID) or not isinstance(claimed[1], UUID):
        raise TypeError("runtime admission did not return a generation and attempt ID")
    generation, attempt_id = claimed[0], claimed[1]
    lease = await _grant_write_lease(conn, agent_id, owner, row, resident)
    if require_active_resident and (
        resident is None or lease is None or lease != resident.write_lease
    ):
        raise ResidentAdmissionNeedsPreflightError
    if lease is not None:
        lease = await activate_admitted_stream(
            conn,
            agent_id,
            row,
            lease,
            prepared_record,
            require_active_epoch=require_active_resident,
        )
    incarnation = RuntimeIncarnation(agent_id, generation, owner, lease)
    event = prepare_event_log(
        event_type="status_change",
        agent_id=agent_id,
        source="system",
        payload=admitted_payload(AgentStatus(row.status))
        | admission_receipt_payload(attempt_id, incarnation),
    )
    recorded = await record_audit_async(conn, event)
    if prepared_record is not None:
        prepared_record.check_stamps()
    return attempt_id, incarnation, recorded


async def _grant_write_lease(
    conn: AsyncConnectionLike,
    agent_id: int,
    owner: UUID,
    row: LockedOwner,
    resident: RuntimeIncarnation | None,
) -> RuntimeWriteLease | None:
    if not await lease_schema_applied(conn):
        return None
    if row.activation_version not in (None, HOSTED_WRITE_ACTIVATION_VERSION):
        raise StaleIncarnationError(f"unsupported write activation for agent {agent_id}")
    if (
        resident is not None
        and resident.require_agent(agent_id).owner == owner
        and resident.write_lease is not None
        and row.status == "idling"
        and await matches_runtime_writer(conn, resident, row)
    ):
        return resident.write_lease

    updated = await (
        await conn.execute(
            "UPDATE agents_meta SET write_lease_id=gen_random_uuid(), runtime_activation_version=%s "
            "WHERE id=%s RETURNING write_lease_id",
            (HOSTED_WRITE_ACTIVATION_VERSION, agent_id),
        )
    ).fetchone()
    if updated is None or not isinstance(updated[0], UUID):
        raise TypeError("write lease grant did not return a UUID")
    return await read_write_lease(conn, agent_id, row, updated[0], HOSTED_WRITE_ACTIVATION_VERSION)


class AdmissionRefusal(StrEnum):
    PLACED_ELSEWHERE = "placed_elsewhere"
    BREAKER = "breaker"
    OTHER = "other"


@dataclass(frozen=True)
class AdmissionRefused:
    reason: AdmissionRefusal
    status: str | None = None
    streak: int | None = None
    suppress_reason: str | None = None
    suppressed_until: datetime | None = None

    def describe(self) -> str:
        match self.reason:
            case AdmissionRefusal.PLACED_ELSEWHERE:
                return f"row is hosted elsewhere (row left {self.status})"
            case AdmissionRefusal.BREAKER:
                until = self.suppressed_until.isoformat() if self.suppressed_until else "no window"
                return (
                    "the recovery breaker is tripped "
                    f"(permanent_reject_streak={self.streak}, "
                    f"wake_suppress_reason={self.suppress_reason}, "
                    f"wake_suppressed_until={until}): an operator restart or a fresh chat "
                    "admits the next turn"
                )
            case AdmissionRefusal.OTHER:
                return f"current agent status is {self.status or 'unknown'}"


# meiva:note
# The columns the refusal classifier reads: the row's status, the machine hosting it, the recovery
# breaker's streak and the wake suppression paired with it. The two nullable columns are matched as
# nullable rather than trusted, so a row of another shape fails here instead of borrowing a reason
# it does not describe.
@dataclass(frozen=True)
class _RefusalRow:
    status: str
    machine: str
    streak: int
    suppress_reason: str | None
    suppressed_until: datetime | None

    @classmethod
    def from_row(cls, row: tuple[object, ...]) -> "_RefusalRow":
        match row:
            case (
                str() as status,
                str() as machine,
                int() as streak,
                object() as reason,
                object() as until,
            ) if (reason is None or isinstance(reason, str)) and (
                until is None or isinstance(until, datetime)
            ):
                return cls(status, machine, streak, reason, until)
            case _:
                raise TypeError("an agents_meta refusal row has columns of unexpected types")


# meiva:note
# Read the placement and breaker again after admission refuses. These fields
# describe current evidence rather than an earlier view of the queue.
async def explain_admission_refusal(
    pool: AsyncPool, agent_id: int, machine: str
) -> AdmissionRefused:
    from base.agents.recovery.breaker import HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS

    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT status,machine,permanent_reject_streak,wake_suppress_reason,"
                "wake_suppressed_until FROM agents_meta WHERE id=%s",
                (agent_id,),
            )
        ).fetchone()
    if row is None:
        return AdmissionRefused(AdmissionRefusal.OTHER)
    refusal = _RefusalRow.from_row(row)
    if refusal.machine != machine:
        return AdmissionRefused(
            AdmissionRefusal.PLACED_ELSEWHERE, status=AgentStatus(refusal.status)
        )
    if refusal.streak >= HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS:
        return AdmissionRefused(
            AdmissionRefusal.BREAKER,
            status=AgentStatus(refusal.status),
            streak=refusal.streak,
            suppress_reason=refusal.suppress_reason,
            suppressed_until=refusal.suppressed_until,
        )
    return AdmissionRefused(AdmissionRefusal.OTHER, status=AgentStatus(refusal.status))


# meiva:note
# Settle an ordinary turn; only durable lifecycle apply releases ownership.
#
# Completed LLM turns clear the fatal marker with last_active_at.
# Parking preserves the fatal marker until a successful model turn.
async def settle_hosted_runtime(
    pool: AsyncPool,
    incarnation: RuntimeIncarnation,
    *,
    bus: EventBus,
    legacy_claims: LegacyClaims | None = None,
) -> bool:
    async with async_write_transaction(pool) as conn:
        try:
            _ = await lock_runtime_writer(conn, incarnation)
        except StaleIncarnationError:
            return False
        cur = await conn.execute(
            "UPDATE agents_meta SET status = 'idling' "
            "WHERE id = %s AND status = 'running' "
            "AND runtime_generation = %s AND runtime_owner = %s",
            (
                incarnation.agent_id,
                incarnation.generation,
                incarnation.owner,
            ),
        )
        changed = cur.rowcount == 1
        if changed:
            await close_admitted_native_inbounds(conn, incarnation, "target_gone", legacy_claims)
        settled_event = (
            await record_audit_async(
                conn,
                prepare_event_log(
                    event_type="status_change",
                    agent_id=incarnation.agent_id,
                    source="system",
                    payload=settled_payload(),
                ),
            )
            if changed
            else None
        )
    if settled_event is not None:
        emit_prepared(settled_event)
    if changed:
        await publish_agent_updated(bus, incarnation.agent_id)
    return changed


# meiva:note
# Record the first unresolved turn failure independently of turn settlement.
# A completed turn clears the stamp. Further failures preserve the original timestamp.
async def stamp_turn_fatal(
    pool: AsyncConnectionSource,
    incarnation: RuntimeIncarnation,
    *,
    reason: str | None = None,
) -> TurnFatalStamp:
    head = None
    async with async_write_transaction(pool) as conn:
        try:
            owner = await lock_runtime_writer(conn, incarnation)
        except StaleIncarnationError:
            return TurnFatalStamp(applied=False)
        external = owner.harness != Harness.MEIVA.value
        public_reason = (
            EXECUTION_FAULT_REASON if external else sanitize_error_text(reason or "") or None
        )
        stamped = await aquery_one(
            conn,
            StampedTurn,
            "UPDATE agents_meta SET last_turn_fatal_at = "
            "COALESCE(last_turn_fatal_at, clock_timestamp()), "
            "last_turn_fatal_reason = COALESCE(%s, last_turn_fatal_reason) "
            "WHERE id = %s AND status = 'running' "
            "AND runtime_generation = %s AND runtime_owner = %s "
            "RETURNING last_admission_at AS admitted_at, clock_timestamp() AS failed_at",
            (public_reason, incarnation.agent_id, incarnation.generation, incarnation.owner),
        )
        lease = incarnation.write_lease
        if (
            stamped is not None
            and stamped.admitted_at is not None
            and external
            and lease is not None
            and lease.epoch is not None
        ):
            head = await append_execution_fault_locked(
                conn,
                incarnation.agent_id,
                lease.epoch,
                admitted_at=stamped.admitted_at,
                failed_at=stamped.failed_at,
            )
    if stamped is not None:
        logger.info(
            "hosted turn crashed — fatal timestamp recorded",
            event="host_turn_corpse_marked",
            agent_id=incarnation.agent_id,
            reason=public_reason,
        )
    return TurnFatalStamp(applied=stamped is not None, timeline_head=head)


# meiva:note
# Whether this agent's last hosted turn died and no completed turn has cleared the fatal marker
# since. A restart the exiting host wrote for a turn the process's death cut short reads it: the
# next host takes that restart as an idle agent's, so the marker is the only durable record that
# the turn was unfinished.
async def turn_crash_marked(pool: AsyncPool, agent_id: int) -> bool:
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT last_turn_fatal_at IS NOT NULL FROM agents_meta WHERE id = %s",
                (agent_id,),
            )
        ).fetchone()
    return row is not None and row[0] is True


# meiva:note
# Close one hosted turn: stamp the fatal marker first, then settle.
# The stamp is best-effort and independent of settlement (which may be
# blocked by unsettled resources): the death evidence must land even when
# the idling write could not. It must also run BEFORE the settle — its CAS
# matches `status='running'`, so a settled row would refuse the stamp.
#
# Returns both halves to the settlement boundary: the crash stamp and
# whether the settle reached idling.
async def settle_and_stamp_turn(
    pool: AsyncConnectionSource,
    incarnation: RuntimeIncarnation,
    *,
    bus: EventBus,
    exited: bool,
    crashed: bool,
    fatal_reason: str | None = None,
    legacy_claims: LegacyClaims | None = None,
) -> TurnSettlement:
    close = turn_close(exited=exited, crashed=crashed)
    stamp: TurnFatalStamp | None = None
    if close.stamp_fatal:
        try:
            stamp = await stamp_turn_fatal(pool, incarnation, reason=fatal_reason)
        except Exception:
            logger.opt(exception=True).warning(
                "fatal marker stamp failed — the row stays alive-"
                "looking until a later stamp or a completed turn",
                event="corpse_stamp_failed",
                agent_id=incarnation.agent_id,
            )
    settled = False
    if close.settle:
        settled = await settle_hosted_runtime(
            pool,
            incarnation,
            bus=bus,
            legacy_claims=legacy_claims,
        )
    if stamp is not None and stamp.timeline_head is not None:
        event = TimelineHead(
            agent_id=incarnation.agent_id, head_seq=str(stamp.timeline_head), freshness="fresh"
        )
        try:
            _ = await bus.publish_best_effort(event.model_dump_json(), context="runtime_timeline")
        except Exception:
            logger.opt(exception=True).warning("Could not publish the failed turn timeline head")
    return TurnSettlement(stamp=stamp, settled=settled)
