# meiva:note
# Hosted incarnation admission and settlement, replacing status-only writes.

from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import assert_never
from uuid import UUID

from loguru import logger
from psycopg import OperationalError
from psycopg.rows import class_row

from agent.ownership.audit_payloads import (
    admitted_payload,
    settled_payload,
)
from agent.ownership.hosted_receipts import (
    admission_receipt_payload,
    read_admission_receipt,
    read_lifecycle_receipt,
    record_lifecycle_receipt,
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
    lifecycle_kind,
    restart_apply,
    shell_cutoff,
    turn_close,
)
from agent.ownership.lifecycle_plan import (
    TurnFatalStamp as TurnFatalStamp,
)
from agent.ownership.lifecycle_plan import (
    TurnSettlement as TurnSettlement,
)
from agent.ownership.transfer_admission import lock_launchable_placement
from base.agents.epochs.model import RecordExtentReader, SwitchExtents
from base.agents.inbox.termination_notice import (
    AncestorTerminationNotice,
    notify_nearest_living_ancestor_async,
)
from base.agents.incarnation.restart_transition import (
    RestartTransition,
    restart_transition_of,
)
from base.agents.incarnation.workspace_generation import lock_workspace_generation_marker
from base.agents.incarnation.write_lease import (
    LockedOwner,
    lease_schema_applied,
    lock_owner,
    lock_runtime_writer,
    matches_runtime_writer,
    read_write_lease,
)
from base.agents.messages.lifecycle_text import fast_acknowledgement_note
from base.agents.messages.termination_notice import termination_message_of
from base.db.protocols import AsyncConnectionLike, AsyncPool, DatabaseLike
from base.db.rows import IdRow
from base.db.transaction import async_write_transaction
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus
from base.lm.harness import sanitize_error_text
from base.native_process.runtime_incarnation import (
    HOSTED_WRITE_ACTIVATION_VERSION,
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)
from base.telemetry import Event, emit_prepared
from base.telemetry.audit_events import prepare_event_log, record_audit_async


# meiva:note
# The four columns of a claimed restart/terminate command, matched by type rather than trusted: a
# row of another shape fails here, naming what it is, instead of carrying an unchecked value into
# the lifecycle write. `content` is the message the command carried, empty for a bare terminate.
@dataclass(frozen=True)
class _LifecycleCommand:
    id: int
    kind: str
    source: str
    content: str
    termination_message: str | None
    transition: RestartTransition | None
    fast_ack_note: str | None

    @classmethod
    def from_row(cls, row: tuple[object, ...]) -> "_LifecycleCommand":
        match row:
            case (int() as id_, str() as kind, str() as source, str() as content, payload):
                return cls(
                    id_,
                    kind,
                    source,
                    content,
                    termination_message_of(content, payload),
                    restart_transition_of(payload),
                    fast_acknowledgement_note(payload),
                )
            case _:
                raise TypeError("a claimed lifecycle command row has columns of unexpected types")


# meiva:note
# Execute the claimed restart/terminate command and mark it done, in one transaction.
#
#     Called after the existing single-flight continuation has safely ended. The
#     agent row is locked and fenced by this incarnation's generation and owner;
#     the oldest claimed command is then executed and closed in the same
#     transaction, so no state exists in which it is half applied. Restart
#     releases ownership, so the next admission creates a new incarnation.
#     Terminate keeps the runtime identity and closes every open terminate of the
#     agent, since one death serves them all. Returns what was applied, or None
#     when the incarnation no longer owns the row or no command was claimed.
#
#     `resume_turn` says the restart ended a turn that was not finished (the claim
#     that took it did not find the agent idle). The same transaction then queues
#     the one pending note that continues that turn (`resume_note`, source
#     the restart's own), so the restart is never done without the note that wakes
#     the agent: the pending scan finds it on this host or the next. An idle agent
#     gets no note, and neither does a terminate.
#
#     Every terminate captures the next shell ID as `shell_cutoff`. Nothing runs
#     after the commit here: the caller executes the post-commit cleanup (the
#     change hint, browser pages and every older shell), so the lifecycle lock is
#     never held across it and the host reports cleanup failures without rolling
#     back the durable death. A periodic reaper closes any race leftovers.
async def _apply_terminate_command(
    conn: AsyncConnectionLike,
    incarnation: RuntimeIncarnation,
    command: _LifecycleCommand,
    session_index: int,
) -> tuple[int, AncestorTerminationNotice | None, Event | None]:
    await conn.execute(
        "UPDATE inbound_messages SET status='done' WHERE agent_id=%s AND kind='terminate' "
        "AND status IN ('pending','claimed')",
        (incarnation.agent_id,),
    )
    cutoff = shell_cutoff(session_index)
    if command.source in ("self", f"agent:{incarnation.agent_id}"):
        await conn.execute(
            "UPDATE agents_meta SET status='terminated',termination_source='user',"
            "last_turn_fatal_reason=NULL WHERE id=%s",
            (incarnation.agent_id,),
        )
    else:
        await conn.execute(
            "UPDATE agents_meta SET status='terminated',termination_source='user' WHERE id=%s",
            (incarnation.agent_id,),
        )
    terminate_event: Event | None = None
    if command.source == "self":
        terminate_payload: dict[str, object] = {"inbound_id": command.id}
        if command.termination_message is not None:
            terminate_payload["message"] = command.termination_message
        terminate_event = await record_audit_async(
            conn,
            prepare_event_log(
                event_type="terminate",
                agent_id=incarnation.agent_id,
                source="self",
                payload=terminate_payload,
            ),
        )
    ancestor_notification = await notify_nearest_living_ancestor_async(
        conn,
        terminated_agent_id=incarnation.agent_id,
        source=command.source,
        message=command.termination_message,
    )
    return cutoff, ancestor_notification, terminate_event


def _switch_extents(
    command: _LifecycleCommand,
    agent_id: int,
    stored_harness: str,
    read_extent: RecordExtentReader | None,
) -> SwitchExtents:
    transition = command.transition
    if read_extent is None or transition is None or transition.target_harness == stored_harness:
        return SwitchExtents()
    return SwitchExtents(
        leaving=read_extent(agent_id, stored_harness),
        arriving=read_extent(agent_id, transition.target_harness),
    )


async def _apply_restart_command(
    conn: AsyncConnectionLike,
    incarnation: RuntimeIncarnation,
    command: _LifecycleCommand,
    *,
    resume_turn: bool,
    stored_harness: str,
    extents: SwitchExtents,
) -> HarnessSwitch | None:
    from base.agents.recovery.breaker import (
        clear_permanent_reject_halt,
        is_operator_recovery_source,
    )

    plan = restart_apply(
        incarnation.agent_id,
        RestartInputs(
            source=command.source,
            message=command.content or None,
            resume_turn=resume_turn,
            transition=command.transition,
        ),
        stored_harness=stored_harness,
        extents=extents,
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
    note = plan.note
    if note is not None:
        await conn.execute(
            "INSERT INTO inbound_messages(agent_id,content,kind,source,payload) "
            "VALUES(%s,%s,'system_note',%s,jsonb_build_object('note_tag',%s::text))",
            (
                incarnation.agent_id,
                note.content,
                note.source,
                note.note_tag,
            ),
        )
    if plan.switches_harness and command.transition is not None:
        return HarnessSwitch(stored_harness, command.transition.target_harness)
    return None


async def _sample_switch_extents(
    pool: AsyncPool, agent_id: int, read_extent: RecordExtentReader | None
) -> tuple[_LifecycleCommand, str, SwitchExtents] | None:
    if read_extent is None:
        return None
    async with pool.connection() as conn:
        stored = await (
            await conn.execute("SELECT harness FROM agents_meta WHERE id=%s", (agent_id,))
        ).fetchone()
        row = await (
            await conn.execute(
                "SELECT id,kind,source,content,payload FROM inbound_messages WHERE agent_id=%s "
                "AND kind IN ('restart','terminate') AND status='claimed' ORDER BY id LIMIT 1",
                (agent_id,),
            )
        ).fetchone()
    if stored is None or not isinstance(stored[0], str) or row is None:
        return None
    command = _LifecycleCommand.from_row(row)
    return command, stored[0], _switch_extents(command, agent_id, stored[0], read_extent)


async def _apply_lifecycle_locked(
    conn: AsyncConnectionLike,
    incarnation: RuntimeIncarnation,
    *,
    resume_turn: bool,
    check_extents: bool,
    sampled: tuple[_LifecycleCommand, str, SwitchExtents] | None,
    command_id: int | None,
) -> tuple[int, AppliedLifecycle, Event | None] | None:
    cutoff: int | None = None
    switch: HarnessSwitch | None = None
    ancestor_notification: AncestorTerminationNotice | None = None
    terminate_event: Event | None = None
    try:
        row = await lock_runtime_writer(conn, incarnation)
    except StaleIncarnationError:
        return None
    cursor = await conn.execute(
        "SELECT id,kind,source,content,payload FROM inbound_messages WHERE agent_id=%s "
        "AND kind IN ('restart','terminate') AND status='claimed' "
        "ORDER BY id LIMIT 1 FOR UPDATE",
        (incarnation.agent_id,),
    )
    claimed = await cursor.fetchone()
    if claimed is None:
        return None
    command = _LifecycleCommand.from_row(claimed)
    if command_id is not None and command.id != command_id:
        return None
    kind = lifecycle_kind(command.kind)
    extents = SwitchExtents()
    if kind == "restart" and check_extents:
        if sampled is None or sampled[:2] != (command, row.harness):
            return None
        extents = sampled[2]
    match kind:
        case "restart":
            switch = await _apply_restart_command(
                conn,
                incarnation,
                command,
                resume_turn=resume_turn,
                stored_harness=row.harness,
                extents=extents,
            )
        case "terminate":
            cutoff, ancestor_notification, terminate_event = await _apply_terminate_command(
                conn, incarnation, command, row.session_index
            )
        case _:
            assert_never(kind)
    applied = AppliedLifecycle(
        kind=kind,
        agent_id=incarnation.agent_id,
        shell_cutoff=cutoff,
        switch=switch,
        ancestor_notification=ancestor_notification,
    )
    await record_lifecycle_receipt(conn, command.id, incarnation, applied)
    return command.id, applied, terminate_event


async def apply_hosted_lifecycle(
    pool: AsyncPool,
    incarnation: RuntimeIncarnation,
    *,
    resume_turn: bool,
    read_extent: RecordExtentReader | None = None,
    command_id: int | None = None,
) -> AppliedLifecycle | None:
    sampled = await _sample_switch_extents(pool, incarnation.agent_id, read_extent)
    prepared: tuple[int, AppliedLifecycle, Event | None] | None = None
    try:
        async with async_write_transaction(pool) as conn:
            if command_id is not None:
                _ = await lock_owner(conn, incarnation.agent_id)
                receipt = await read_lifecycle_receipt(conn, command_id, incarnation)
                if receipt is not None:
                    return receipt
            prepared = await _apply_lifecycle_locked(
                conn,
                incarnation,
                resume_turn=resume_turn,
                check_extents=read_extent is not None,
                sampled=sampled,
                command_id=command_id,
            )
    except OperationalError:
        if prepared is None:
            raise
        async with async_write_transaction(pool) as conn:
            _ = await lock_owner(conn, incarnation.agent_id)
            receipt = await read_lifecycle_receipt(conn, prepared[0], incarnation)
        if receipt is None:
            raise
        prepared = prepared[0], receipt, prepared[2]
    if prepared is None:
        return None
    _, applied, terminate_event = prepared
    if terminate_event is not None:
        emit_prepared(terminate_event)
    return applied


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
) -> RuntimeIncarnation | None:
    _ = db
    prepared: tuple[UUID, RuntimeIncarnation, Event] | None = None
    with ExitStack() as local:
        marker = None
        if home is not None:
            try:
                marker = local.enter_context(
                    lock_workspace_generation_marker(home=home, agent_id=agent_id, blocking=False)
                )
            except BlockingIOError:
                return None
        try:
            async with async_write_transaction(pool) as conn:
                if await lock_launchable_placement(conn, agent_id, machine, marker) is None:
                    return None
                row = await lock_owner(conn, agent_id)
                if admission_attempt_id is not None:
                    receipt = await read_admission_receipt(conn, agent_id, owner, admission_attempt_id)
                    if receipt is not None:
                        return receipt
                if row is None or row.machine != machine or row.status not in ("idling", "running"):
                    return None
                prepared = await _admit_locked(
                    conn, agent_id, owner, row, resident, admission_attempt_id
                )
        except OperationalError:
            if prepared is None:
                raise
            async with async_write_transaction(pool) as conn:
                if await lock_launchable_placement(conn, agent_id, machine, marker) is None:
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


async def _admit_locked(
    conn: AsyncConnectionLike,
    agent_id: int,
    owner: UUID,
    row: LockedOwner,
    resident: RuntimeIncarnation | None,
    admission_attempt_id: UUID | None,
) -> tuple[UUID, RuntimeIncarnation, Event] | None:
    from base.agents.recovery.breaker import admit_pending_wake_locked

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
    incarnation = RuntimeIncarnation(agent_id, generation, owner, lease)
    event = prepare_event_log(
        event_type="status_change",
        agent_id=agent_id,
        source="system",
        payload=admitted_payload(row.status) | admission_receipt_payload(attempt_id, incarnation),
    )
    return attempt_id, incarnation, await record_audit_async(conn, event)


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


# meiva:note
# Why a turn was not admitted.
#
# `admit_hosted_runtime` answers None for four different situations, and one log line used
# to name two of them ("terminated or placed elsewhere"). The 2026-10-27 incident was the
# third — a tripped recovery breaker — and the message pointed readers at placement instead
# of at `permanent_reject_streak`, which is what had to be fixed by hand. The readings ride
# along so the caller can print the breaker's own numbers without a second query.
class AdmissionRefusal(StrEnum):
    TERMINATED = "terminated"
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

    # meiva:note
    # The one sentence a reader gets, and the numbers the repair needs. Each branch names its
    # own repair; the leftover branch (`other`) deliberately shares no wording with the other
    # three, so a reader can never mistake a race for a terminated row, a foreign host or a
    # tripped breaker.
    def describe(self) -> str:
        match self.reason:
            case AdmissionRefusal.TERMINATED:
                return f"row is terminated (row left {self.status})"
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
                return f"the row changed under this read (row left {self.status})"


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
# Classify a refusal by reading the row. Callers use this only after admission returned
# None, so it costs one extra SELECT on a path that is already idle.
#
# Order is the honest one: a terminated row is terminated whatever else is on it, then a row
# owned elsewhere, then a tripped breaker. `other` is the leftover — the row changed between
# the admission read and this one, or an idling row on this machine with a clear breaker was
# refused for a reason none of these describe — and it must never borrow another reason's
# wording.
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
    if refusal.status == "terminated":
        return AdmissionRefused(AdmissionRefusal.TERMINATED, status=refusal.status)
    if refusal.machine != machine:
        return AdmissionRefused(AdmissionRefusal.PLACED_ELSEWHERE, status=refusal.status)
    if refusal.streak >= HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS:
        return AdmissionRefused(
            AdmissionRefusal.BREAKER,
            status=refusal.status,
            streak=refusal.streak,
            suppress_reason=refusal.suppress_reason,
            suppressed_until=refusal.suppressed_until,
        )
    return AdmissionRefused(AdmissionRefusal.OTHER, status=refusal.status)


# meiva:note
# Settle an ordinary turn; only durable lifecycle apply releases ownership.
#
# The corpse marker `last_turn_fatal_at` is deliberately untouched here:
# a completed LLM turn already cleared it atomically (`_persist_last_active`
# writes `last_active_at` and clears the marker in one UPDATE — the only
# `last_active_at` writer), while a no-work park (crash-fresh halted claim
# or an open circuit breaker) leaves it for the reaper. Writing it here would
# only relabel a crash-dead row healthy.
async def settle_hosted_runtime(
    pool: AsyncPool,
    incarnation: RuntimeIncarnation,
    *,
    bus: EventBus,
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
# Mark this incarnation's row crash-dead after the hosted runner saw the
# turn die (fatal LLM class or an unclassified exception).
#
# COALESCE keeps the FIRST death since the last completed LLM turn: a corpse
# re-woken by heartbeats keeps re-crashing, and re-stamping each time would
# restart the reap grace forever — the reaper would never fire. Recovery
# clears the mark (a completed LLM turn, or the resurrect transition), so the
# next crash re-arms it fresh.
#
# Best-effort and settle-independent: a settlement blocked by unsettled
# resources must not lose the death evidence (the 5858 corpse settled 3m52s
# after its last turn ended; the stamp landed regardless).
async def stamp_turn_fatal(
    pool: AsyncPool,
    incarnation: RuntimeIncarnation,
    *,
    reason: str | None = None,
) -> TurnFatalStamp:
    sanitized = (sanitize_error_text(reason) or None) if reason else None
    async with async_write_transaction(pool) as conn:
        try:
            _ = await lock_runtime_writer(conn, incarnation)
        except StaleIncarnationError:
            return TurnFatalStamp(applied=False)
        cur = await conn.execute(
            "UPDATE agents_meta SET last_turn_fatal_at = "
            "COALESCE(last_turn_fatal_at, clock_timestamp()), "
            "last_turn_fatal_reason = COALESCE(%s, last_turn_fatal_reason) "
            "WHERE id = %s AND status = 'running' "
            "AND runtime_generation = %s AND runtime_owner = %s RETURNING id",
            (sanitized, incarnation.agent_id, incarnation.generation, incarnation.owner),
        )
        applied = await cur.fetchone() is not None
    if applied:
        logger.info(
            "hosted turn crashed — corpse marked for the reaper",
            event="host_turn_corpse_marked",
            agent_id=incarnation.agent_id,
            reason=sanitized,
        )
    return TurnFatalStamp(applied=applied)


# meiva:note
# Whether this agent's last hosted turn died and no completed turn has cleared the corpse marker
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
# Close one hosted turn: stamp the corpse marker first, then settle.
#
# The stamp is best-effort and independent of settlement (which may be
# blocked by unsettled resources): the death evidence must land even when
# the idling write could not. It must also run BEFORE the settle — its CAS
# matches `status='running'`, so a settled row would refuse the stamp.
#
# Returns both halves to the settlement boundary: the crash stamp and
# whether the settle reached idling.
async def settle_and_stamp_turn(
    pool: AsyncPool,
    incarnation: RuntimeIncarnation,
    *,
    bus: EventBus,
    exited: bool,
    crashed: bool,
    fatal_reason: str | None = None,
) -> TurnSettlement:
    close = turn_close(exited=exited, crashed=crashed)
    stamp: TurnFatalStamp | None = None
    if close.stamp_fatal:
        try:
            stamp = await stamp_turn_fatal(pool, incarnation, reason=fatal_reason)
        except Exception:
            logger.opt(exception=True).warning(
                "corpse marker stamp failed — the row stays alive-"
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
        )
    return TurnSettlement(stamp=stamp, settled=settled)


# meiva:note
# Host start: this machine's `running` rows belong to a host that no longer exists
# (one host per machine and home), so each becomes idling. The next wake admits
# it under the new boot. This is the only place a stale row is settled.
async def settle_running_rows_at_start(pool: AsyncPool, machine: str) -> list[int]:
    async with (
        async_write_transaction(pool) as conn,
        conn.cursor(row_factory=class_row(IdRow)) as cur,
    ):
        await cur.execute(
            "UPDATE agents_meta SET status = 'idling' "
            "WHERE status = 'running' AND machine = %s RETURNING id",
            (machine,),
        )
        settled = [row.id for row in await cur.fetchall()]
    if settled:
        logger.info(
            "hosted start: settled {n} running row(s) {ids}",
            event="host_stale_running_settled",
            n=len(settled),
            ids=settled,
        )
    return settled
