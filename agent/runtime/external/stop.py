from dataclasses import asdict, dataclass, replace
from typing import Literal

from psycopg.types.json import Jsonb

from agent.ownership.inbound import lock_inbound_owner
from base.agents.context import MeivaContext
from base.agents.incarnation.write_lease import runtime_write_is_current
from base.db.protocols import AsyncPool
from base.db.rows import aquery_all
from base.db.transaction import async_write_transaction
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.cancel import CancelReport
from base.lm.harness.engine import CloseEvidence
from base.lm.harness.process import process_proven_gone
from base.native_process.runtime_incarnation import RuntimeIncarnation, StopTarget


@dataclass(frozen=True, slots=True)
class ExternalStop:
    command_id: int
    runtime_generation: str
    process_generation: int
    session_id: str | None
    turn_id: str | None

    @property
    def identity(self) -> Jsonb:
        return Jsonb(asdict(self))

    @property
    def turn_target(self) -> StopTarget:
        return StopTarget(self.process_generation, self.session_id, self.turn_id)


type StopState = Literal["requested", "unknown", "stopped", "target_gone", "fenced"]


async def request_stop(
    ctx: MeivaContext,
    agent_id: int,
    command_id: int,
    turn_id: str | None,
    generation: int,
    session_id: str | None,
) -> ExternalStop | None:
    pool = ctx.ops_pool
    if pool is None:
        return None
    incarnation = ctx.require_original_incarnation(agent_id)
    target = ExternalStop(command_id, str(incarnation.generation), generation, session_id, turn_id)
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        changed = await conn.execute(
            "UPDATE inbound_messages SET status='claimed', claimed_at=statement_timestamp(), "
            "payload=COALESCE(payload,'{}'::jsonb)||jsonb_build_object('external_stop', "
            "jsonb_build_object('target',%s::jsonb,'state','requested','machine', "
            "(SELECT machine FROM agents_meta WHERE id=%s))) "
            "WHERE agent_id=%s AND id=%s AND kind='interrupt' AND status='pending' "
            "AND payload->'external_stop' IS NULL",
            (target.identity, agent_id, agent_id, command_id),
        )
    return target if changed.rowcount == 1 else None


def _cancel_summary(report: CancelReport) -> Jsonb:
    return Jsonb(
        asdict(
            replace(
                report,
                observed=tuple(replace(item, command="") for item in report.observed),
                remaining=tuple(replace(item, command="") for item in report.remaining),
            )
        )
    )


async def record_stop(
    ctx: MeivaContext,
    agent_id: int,
    target: ExternalStop,
    *,
    state: StopState,
    report: CancelReport | None,
    close: CloseEvidence | None = None,
) -> None:
    pool = ctx.ops_pool
    if pool is None:
        return
    incarnation = ctx.require_original_incarnation(agent_id)
    if target.runtime_generation != str(incarnation.generation):
        return
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        _ = await conn.execute(
            "UPDATE inbound_messages SET status=CASE WHEN %s THEN 'done' ELSE 'claimed' END, "
            "payload=jsonb_set(payload,'{external_stop}',payload->'external_stop' || "
            "jsonb_build_object('state',%s::text,"
            "'cancel',COALESCE(%s::jsonb,payload->'external_stop'->'cancel'),"
            "'close',COALESCE(%s::jsonb,payload->'external_stop'->'close'))) "
            "WHERE agent_id=%s AND id=%s AND status='claimed' AND "
            "payload->'external_stop'->'target'=%s::jsonb",
            (
                state in ("stopped", "target_gone", "fenced"),
                state,
                None if report is None else _cancel_summary(report),
                None if close is None else Jsonb(asdict(close)),
                agent_id,
                target.command_id,
                target.identity,
            ),
        )


async def record_harness_exit(
    pool: AsyncPool,
    agent_id: int,
    exit_code: int | None,
    incarnation: RuntimeIncarnation | None,
) -> None:
    async with async_write_transaction(pool) as conn:
        if not await runtime_write_is_current(agent_id, incarnation, conn):
            return
        _ = await conn.execute(
            "UPDATE agents_meta SET harness_exit_code = %s, harness_exit_at = now() WHERE id = %s",
            (exit_code, agent_id),
        )


async def record_retired_stops(
    pool: AsyncPool, incarnation: RuntimeIncarnation, close: CloseEvidence
) -> None:
    agent_id = incarnation.agent_id
    async with async_write_transaction(pool) as conn:
        if not await runtime_write_is_current(agent_id, incarnation, conn):
            return
        _ = await conn.execute(
            "UPDATE inbound_messages SET payload=jsonb_set(payload,'{external_stop,close}',%s::jsonb) "
            "WHERE agent_id=%s AND kind='interrupt' AND status='claimed' "
            "AND payload->'external_stop'->'target'@>jsonb_build_object("
            "'runtime_generation',%s::text,'process_generation',%s::int,'session_id',%s::text)",
            (
                Jsonb(asdict(close)),
                agent_id,
                str(incarnation.generation),
                close.generation,
                close.session_id,
            ),
        )


def close_proves_isolation(close: object, *, same_machine: bool) -> bool:
    if not is_object_dict(close):
        return False
    if close.get("isolated") is True:
        return True
    if not same_machine or close.get("exit_code") is None or close.get("isolated") is not False:
        return False
    residue = close.get("residue")
    return (
        is_object_list(residue) and bool(residue) and all(_gone_identity(item) for item in residue)
    )


def _gone_identity(item: object) -> bool:
    match item:
        case [int() as pid, float() as started] if pid > 0:
            return process_proven_gone(pid, started)
        case _:
            return False


def cancel_residue_gone(cancel: object) -> bool:
    if cancel is None:
        return True
    if not is_object_dict(cancel) or not is_object_list(residue := cancel.get("remaining")):
        return False
    return all(
        is_object_dict(process)
        and isinstance(pid := process.get("pid"), int)
        and pid > 0
        and process_proven_gone(pid)
        for process in residue
    )


@dataclass(frozen=True, slots=True)
class _PendingStop:
    command_id: int
    receipt: object


async def recover_external_stops(ctx: MeivaContext, agent_id: int) -> bool:
    pool = ctx.ops_pool
    if pool is None:
        return True
    async with pool.connection() as conn:
        rows = await aquery_all(
            conn,
            _PendingStop,
            "SELECT id AS command_id,payload->'external_stop' AS receipt FROM inbound_messages "
            "WHERE agent_id=%s AND kind='interrupt' AND status='claimed' "
            "AND payload->'external_stop' IS NOT NULL ORDER BY id",
            (agent_id,),
        )
    fenced: list[tuple[int, Jsonb]] = []
    pending = False
    for row in rows:
        receipt = row.receipt
        if not is_object_dict(receipt):
            pending = True
            continue
        same_machine = receipt.get("machine") == ctx.require_machine().name()
        if (
            same_machine
            and close_proves_isolation(receipt.get("close"), same_machine=same_machine)
            and cancel_residue_gone(receipt.get("cancel"))
        ):
            fenced.append((row.command_id, Jsonb(receipt)))
        else:
            pending = True
    if fenced:
        async with async_write_transaction(pool) as conn:
            await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
            for command_id, receipt in fenced:
                changed = await conn.execute(
                    "UPDATE inbound_messages SET status='done', payload=jsonb_set("
                    "payload,'{external_stop,state}','\"fenced\"'::jsonb) "
                    "WHERE agent_id=%s AND id=%s AND status='claimed' "
                    "AND payload->'external_stop'=%s::jsonb",
                    (agent_id, command_id, receipt),
                )
                pending |= changed.rowcount != 1
    return not pending
