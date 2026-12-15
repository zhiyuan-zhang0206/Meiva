import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.tests.ownership_support import agent_row, insert
from base.agents.recovery.breaker import (
    HALT_REASON_HARNESS_AUTH,
    HALT_REASON_PREPARATION_IMPORT,
    HALT_REASON_TURN_STALLED,
    PERMANENT_REJECT_REASON_BILLING,
    record_harness_halt,
    record_permanent_reject_turn,
)
from base.clock import SYSTEM_TIMERS
from base.daemon.health import start_health_server, stop_health_server
from base.daemon.tests.health_support import unknown_image
from base.events.live.bus import EventBus
from base.native_process.runtime_incarnation import StaleIncarnationError
from base.sessions.pty.tests.pty_service import pty_service as pty_service
from base.sessions.pty.tests.pty_shells import gone, new, shell_process
from ops.cluster_status import ShellCleanup
from ops.rpc_schemas import ReleaseAgentRequest, ReleaseAgentResponse
from services.agent_runner.agent_host.dispatcher import TurnScheduler
from services.agent_runner.agent_host.health_routes import release_agent_route
from services.agent_runner.agent_host.lifecycle.release import release_resources
from services.agent_runner.agent_host.scheduling.pending_wakes import scan_rows


@dataclass(frozen=True)
class _LocalAgentHost:
    home: Path
    health_port: int


async def _release_agent_on_host(
    agent_id: int, body: ReleaseAgentRequest, *, host: _LocalAgentHost
) -> ReleaseAgentResponse:
    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        response = await client.post(
            f"http://127.0.0.1:{host.health_port}/release-agent",
            json={"agent_id": agent_id, "request": body.model_dump(mode="json")},
        )
        _ = response.raise_for_status()
    return ReleaseAgentResponse.model_validate_json(response.content)


def _seed(db_conn: psycopg.Connection) -> tuple[int, int]:
    target = agent_row(db_conn)
    existing_chat = insert(db_conn, target)
    _ = db_conn.execute("UPDATE agents_meta SET session_index = 1 WHERE id = %s", (target,))
    _ = db_conn.execute(
        "INSERT INTO schedules (name, script, command, machine, owner_agent_id, "
        "trigger_kind, interval_seconds, created_by_agent_id) "
        "VALUES ('owned', '', 'pass', 'claim-test', %s, 'every', 60, NULL), "
        "('system', '', 'pass', 'claim-test', NULL, 'every', 60, %s)",
        (target, target),
    )
    db_conn.commit()
    return target, existing_chat


def _check_retained_state(db_conn: psycopg.Connection, target: int, existing_chat: int) -> None:
    assert db_conn.execute(
        "SELECT status, display_to_user FROM agents_meta WHERE id = %s",
        (target,),
    ).fetchone() == ("idling", False)
    assert db_conn.execute(
        "SELECT name, enabled, status, owner_agent_id, created_by_agent_id FROM schedules "
        "WHERE owner_agent_id = %s OR name = 'system' "
        "ORDER BY name",
        (target,),
    ).fetchall() == [
        ("owned", False, "cancelled", target, None),
        ("system", True, "stopped", None, target),
    ]
    assert db_conn.execute(
        "SELECT content, source, payload->>'passive' FROM inbound_messages "
        "WHERE agent_id = %s AND kind = 'system_note'",
        (target,),
    ).fetchone() == ("Runtime resources released by agent:42. Clean up", "agent:42", "true")
    assert db_conn.execute(
        "SELECT content, status, payload->>'consumed_without_execution', payload->>'released' "
        "FROM inbound_messages WHERE id = %s",
        (existing_chat,),
    ).fetchone() == ("durable", "done", "true", "true")


async def _wake_for_new_chat(
    db_conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    scheduler: TurnScheduler,
    target: int,
) -> None:
    _ = insert(db_conn, target)
    wakes = await scan_rows(pool, "claim-test")
    assert wakes == [target]
    _ = scheduler.wake(wakes[0])


@pytest.mark.parametrize("advance", [False, True])
async def test_release_fences_shells_outside_owner_transaction(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    unit_home: Path,
    advance: bool,
) -> None:
    agent, inbound = _seed(db_conn)

    def kill_shells(agent_id: int, *, before_session_index: int, home: Path) -> ShellCleanup:
        assert (agent_id, before_session_index, home) == (agent, 1, unit_home)
        with db_conn.transaction():
            _ = db_conn.execute("SET LOCAL lock_timeout = '250ms'")
            assert db_conn.execute(
                "SELECT id FROM agents_meta WHERE id=%s FOR UPDATE", (agent,)
            ).fetchone() == (agent,)
            if advance:
                _ = db_conn.execute("UPDATE agents_meta SET session_index=2 WHERE id=%s", (agent,))
        return ShellCleanup([], fenced=True)

    release = partial(
        release_resources,
        agent,
        ReleaseAgentRequest(),
        pool=aops_pool,
        bus=event_bus,
        machine="claim-test",
        home=unit_home,
        kill_shells=kill_shells,
    )
    if advance:
        with pytest.raises(StaleIncarnationError, match="changed during shell release"):
            _ = await release()
    else:
        assert (await release()).status == "idling"
    assert db_conn.execute(
        "SELECT status FROM inbound_messages WHERE id=%s", (inbound,)
    ).fetchone() == ("pending" if advance else "done",)


@pytest.mark.usefixtures("pty_service")
async def test_release_drains_turn_and_reclaims_resources_without_terminating(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    unit_home: Path,
) -> None:
    target, existing_chat = _seed(db_conn)
    name = f"meiva-agent-{target}-shell-0-build"
    assert new(name, unit_home)
    child = shell_process(name)
    entered = asyncio.Event()
    drained = asyncio.Event()
    resumed = asyncio.Event()
    settle_resources = partial(
        release_resources, pool=aops_pool, bus=event_bus, machine="claim-test", home=unit_home
    )

    async def run_turn(agent_id: int) -> None:
        assert agent_id == target
        if drained.is_set():
            assert db_conn.execute(
                "SELECT content FROM inbound_messages WHERE agent_id = %s AND kind = 'chat' "
                "AND status = 'pending'",
                (target,),
            ).fetchone() == ("durable",)
            resumed.set()
            return

        _ = db_conn.execute("UPDATE agents_meta SET status = 'running' WHERE id = %s", (target,))
        db_conn.commit()
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            _ = db_conn.execute("UPDATE agents_meta SET status = 'idling' WHERE id = %s", (target,))
            db_conn.commit()
            drained.set()

    async def finish(agent_id: int, request: ReleaseAgentRequest) -> ReleaseAgentResponse:
        assert drained.is_set()
        assert scheduler.wake(agent_id) is None
        return await settle_resources(agent_id, request)

    scheduler = TurnScheduler(run_turn, timers=SYSTEM_TIMERS)
    server = await start_health_server(
        "agent_host",
        0,
        home=unit_home,
        image=unknown_image(),
        extra_routes={("POST", "/release-agent"): release_agent_route(scheduler, finish)},
    )
    try:
        _ = scheduler.wake(target)
        await asyncio.wait_for(entered.wait(), timeout=2)
        (sock,) = server.sockets
        host = _LocalAgentHost(unit_home, int(sock.getsockname()[1]))
        answer = await _release_agent_on_host(
            target, ReleaseAgentRequest(hide=True, source="agent:42", message="Clean up"), host=host
        )
        assert answer.status == "idling"
        assert answer.visibility_supported is True
        assert answer.killed_shell_ids == [0]
        assert len(answer.cancelled_schedule_ids) == 1
        assert gone(child)
        assert await scan_rows(aops_pool, "claim-test") == []
        _check_retained_state(db_conn, target, existing_chat)
        await _wake_for_new_chat(db_conn, aops_pool, scheduler, target)
        await asyncio.wait_for(resumed.wait(), timeout=2)
    finally:
        await stop_health_server(server)
        await scheduler.aclose()


@pytest.mark.usefixtures("pty_service")
async def test_release_settles_claimed_inbox_and_hides_idling_agent(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    unit_home: Path,
) -> None:
    target = agent_row(db_conn)
    existing_chat = insert(db_conn, target)
    _ = db_conn.execute(
        "UPDATE inbound_messages SET status = 'claimed', claimed_at = now(), "
        "payload = jsonb_build_object('retained', 'original'::text) WHERE id = %s",
        (existing_chat,),
    )
    db_conn.commit()

    answer = await release_resources(
        target,
        ReleaseAgentRequest(hide=True),
        pool=aops_pool,
        bus=event_bus,
        machine="claim-test",
        home=unit_home,
    )

    assert answer.status == "idling"
    assert answer.visibility_supported is True
    assert db_conn.execute(
        "SELECT status, display_to_user FROM agents_meta WHERE id = %s", (target,)
    ).fetchone() == ("idling", False)
    assert db_conn.execute(
        "SELECT content, status, claimed_at IS NOT NULL, payload FROM inbound_messages WHERE id = %s",
        (existing_chat,),
    ).fetchone() == (
        "durable",
        "done",
        True,
        {"retained": "original", "consumed_without_execution": True, "released": True},
    )
    assert await scan_rows(aops_pool, "claim-test") == []
    assert db_conn.execute(
        "SELECT event_name, source FROM audit_events WHERE agent_id=%s AND event_name='agent_release'",
        (target,),
    ).fetchall() == [("agent_release", "user")]


@pytest.mark.parametrize(
    "reason",
    [
        HALT_REASON_PREPARATION_IMPORT,
        HALT_REASON_TURN_STALLED,
        HALT_REASON_HARNESS_AUTH,
        PERMANENT_REJECT_REASON_BILLING,
    ],
)
@pytest.mark.usefixtures("pty_service")
async def test_release_clears_recovery_breaker_halt_and_preserves_other_cooldowns(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    unit_home: Path,
    reason: str,
) -> None:
    target = agent_row(db_conn)
    existing_chat = insert(db_conn, target)
    db_conn.commit()
    if reason == PERMANENT_REJECT_REASON_BILLING:
        assert await record_permanent_reject_turn(aops_pool, target, reason) == 1
    else:
        async with aops_pool.connection() as conn, conn.transaction():
            await record_harness_halt(conn, target, reason)
        _ = db_conn.execute(
            "UPDATE agents_meta SET wake_suppressed_until = now() + interval '5 minutes', "
            "wake_suppress_reason = 'stranded_wake' WHERE id = %s",
            (target,),
        )
        db_conn.commit()

    answer = await release_resources(
        target,
        ReleaseAgentRequest(hide=True),
        pool=aops_pool,
        bus=event_bus,
        machine="claim-test",
        home=unit_home,
    )

    assert answer.status == "idling"
    assert db_conn.execute(
        "SELECT permanent_reject_streak, recovery_halted_at, last_permanent_reject_reason "
        "FROM agents_meta WHERE id = %s",
        (target,),
    ).fetchone() == (0, None, None)
    if reason == PERMANENT_REJECT_REASON_BILLING:
        assert db_conn.execute(
            "SELECT wake_suppressed_until, wake_suppress_reason FROM agents_meta WHERE id = %s",
            (target,),
        ).fetchone() == (None, None)
    else:
        assert db_conn.execute(
            "SELECT wake_suppressed_until > now(), wake_suppress_reason FROM agents_meta WHERE id = %s",
            (target,),
        ).fetchone() == (True, "stranded_wake")
    assert db_conn.execute(
        "SELECT status, payload->>'released' FROM inbound_messages WHERE id = %s",
        (existing_chat,),
    ).fetchone() == ("done", "true")
