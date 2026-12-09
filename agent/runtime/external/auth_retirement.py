from dataclasses import asdict, dataclass

from psycopg.types.json import Jsonb

from agent.ownership.inbound import lock_inbound_owner
from agent.runtime.external.stop import close_proves_isolation
from base.agents.context import MeivaContext
from base.agents.recovery.breaker import (
    HALT_REASON_HARNESS_AUTH,
    clear_verified_harness_auth_halt,
    record_harness_halt,
)
from base.db.rows import aquery_one
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import HARNESS_AUTH_RETIREMENT
from base.host.boundary.json_values import is_object_dict
from base.lm.harness import HarnessBridge


@dataclass(frozen=True, slots=True)
class AuthRetirement:
    runtime_generation: str
    process_generation: int
    session_id: str | None
    turn_id: str | None
    credential_revision: str | None
    harness: str


@dataclass(frozen=True, slots=True)
class _AuthState:
    reason: str | None
    receipt: object


async def begin_auth_retirement(
    ctx: MeivaContext, agent_id: int, bridge: HarnessBridge, turn_id: str | None
) -> AuthRetirement | None:
    incarnation = ctx.require_original_incarnation(agent_id)
    target = AuthRetirement(
        str(incarnation.generation),
        bridge.generation,
        bridge.session_id,
        turn_id,
        bridge.credential_revision,
        ctx.harness.value,
    )
    pool = ctx.ops_pool
    if pool is None:
        raise RuntimeError("hosted authentication retirement requires a database")
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=incarnation)
        await record_harness_halt(conn, agent_id, HALT_REASON_HARNESS_AUTH)
        marker = await conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s", (HARNESS_AUTH_RETIREMENT,)
        )
        if await marker.fetchone() is None:
            return None
        _ = await conn.execute(
            "UPDATE agents_meta SET harness_auth_retirement=jsonb_build_object("
            "'target',%s::jsonb,'machine',machine,'closed',NULL) WHERE id=%s",
            (Jsonb(asdict(target)), agent_id),
        )
    return target


async def finish_auth_retirement(
    ctx: MeivaContext, agent_id: int, target: AuthRetirement, bridge: HarnessBridge, *, closed: bool
) -> None:
    close = bridge.last_retirement
    if close is None or (close.generation, close.session_id) != (
        target.process_generation,
        target.session_id,
    ):
        return
    pool = ctx.ops_pool
    if pool is None:
        raise RuntimeError("hosted authentication retirement requires a database")
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        _ = await conn.execute(
            "UPDATE agents_meta SET harness_auth_retirement=harness_auth_retirement || "
            "jsonb_build_object('closed',%s::bool,'close',%s::jsonb) WHERE id=%s "
            "AND last_permanent_reject_reason=%s AND harness_auth_retirement->'target'=%s::jsonb",
            (
                closed,
                Jsonb(asdict(close)),
                agent_id,
                HALT_REASON_HARNESS_AUTH,
                Jsonb(asdict(target)),
            ),
        )


async def auth_allows_foreground(ctx: MeivaContext, agent_id: int) -> bool:
    pool = ctx.ops_pool
    if pool is None:
        raise RuntimeError("hosted authentication admission requires a database")
    async with pool.connection() as conn:
        row = await aquery_one(
            conn,
            _AuthState,
            "SELECT last_permanent_reject_reason AS reason, "
            "to_jsonb(agents_meta)->'harness_auth_retirement' AS receipt "
            "FROM agents_meta WHERE id=%s",
            (agent_id,),
        )
    if row is None:
        return False
    if row.reason != HALT_REASON_HARNESS_AUTH:
        return True
    receipt = row.receipt
    if receipt is None:
        return False
    target = _isolated_target(receipt, ctx.harness.value, ctx.require_machine().name())
    if target is None:
        return False
    recorded = target.get("credential_revision")
    previous = recorded if isinstance(recorded, str) else None
    bridge = ctx.require_harness_bridge()
    if not isinstance(bridge, HarnessBridge) or bridge.credential_authority is None:
        return False
    revision = await bridge.credential_authority.verify(previous)
    if not revision or revision == previous:
        return False
    async with async_write_transaction(pool) as conn:
        await lock_inbound_owner(conn, agent_id, incarnation=ctx.original_incarnation)
        return await clear_verified_harness_auth_halt(
            conn, agent_id, revision=revision, expected_retirement=receipt
        )


# meiva:link base/agents/docs/harness/availability.md
def _isolated_target(receipt: object, harness: str, machine: str) -> dict[str, object] | None:
    if not is_object_dict(receipt):
        return None
    target, close = receipt.get("target"), receipt.get("close")
    if not is_object_dict(target) or not is_object_dict(close):
        return None
    if (
        target.get("harness") != harness
        or target.get("process_generation") != close.get("generation")
        or target.get("session_id") != close.get("session_id")
        or not close_proves_isolation(close, same_machine=receipt.get("machine") == machine)
    ):
        return None
    return target
