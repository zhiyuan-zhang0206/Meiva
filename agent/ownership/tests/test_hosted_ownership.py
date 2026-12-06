import asyncio
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.boot_recovery import recover_interrupted_turns_at_start
from agent.ownership.hosted import (
    AdmissionRefusal,
    admit_hosted_runtime,
    explain_admission_refusal,
    settle_hosted_runtime,
    stamp_turn_fatal,
)
from agent.ownership.tests.ownership_support import BusTap, insert
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.native_process.runtime_incarnation import RuntimeIncarnation


def _agent(conn: psycopg.Connection, *, pending: bool = True) -> int:
    agent_id = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta (id, status, machine) VALUES (%s, 'idling', 'host-test') "
        "ON CONFLICT (id) DO UPDATE SET status = 'idling', machine = 'host-test'",
        (agent_id,),
    )
    conn.commit()
    if pending:
        insert(conn, agent_id)
    return agent_id


async def test_settlement_publishes_the_agent_updated_hint(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    bus_tap: BusTap,
) -> None:
    agent_id = _agent(db_conn)
    incarnation = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert incarnation is not None
    assert await bus_tap.agent_updated_ids() == []

    assert await settle_hosted_runtime(aops_pool, incarnation, bus=event_bus)

    assert await bus_tap.agent_updated_ids() == [agent_id]


async def test_resident_can_keep_lease_while_reborrowing_foreground_slot(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id, owner = _agent(db_conn), uuid4()
    first = await admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database)
    assert first is not None
    assert await settle_hosted_runtime(
        aops_pool,
        first,
        bus=event_bus,
    )
    second = await admit_hosted_runtime(
        aops_pool, agent_id, "host-test", owner, db=database, resident=first
    )
    assert second == first


@pytest.mark.parametrize("status", ["running", "idling"])
async def test_another_owner_takes_over_and_fences_the_old_settlement(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    status: str,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id = _agent(db_conn)
    old = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert old is not None
    if status == "idling":
        assert await settle_hosted_runtime(aops_pool, old, bus=event_bus)
    new = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert new is not None and new.generation != old.generation
    assert not await settle_hosted_runtime(aops_pool, old, bus=event_bus)


async def test_admission_and_settlement_record_the_status_they_moved_from_and_to(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id = _agent(db_conn)
    assert await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    takeover = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert takeover is not None
    assert await settle_hosted_runtime(aops_pool, takeover, bus=event_bus)

    assert db_conn.execute(
        "SELECT attributes->>'from', attributes->>'to' FROM audit_events "
        "WHERE agent_id = %s AND event_name = 'status_change' ORDER BY id",
        (agent_id,),
    ).fetchall() == [("idling", "running"), ("running", "running"), ("running", "idling")]


async def test_admission_accepts_hidden_idling_and_refuses_other_machine_rows(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    hidden, elsewhere = _agent(db_conn), _agent(db_conn)
    db_conn.execute("UPDATE agents_meta SET display_to_user=FALSE WHERE id=%s", (hidden,))
    db_conn.execute("UPDATE agents_meta SET machine='other-host' WHERE id=%s", (elsewhere,))
    db_conn.commit()
    admitted = await admit_hosted_runtime(aops_pool, hidden, "host-test", uuid4(), db=database)
    assert admitted is not None
    assert db_conn.execute("SELECT status FROM agents_meta WHERE id=%s", (hidden,)).fetchone() == (
        "running",
    )
    assert (
        await admit_hosted_runtime(aops_pool, elsewhere, "host-test", uuid4(), db=database) is None
    )
    assert db_conn.execute(
        "SELECT status, machine, runtime_owner FROM agents_meta WHERE id=%s", (elsewhere,)
    ).fetchone() == ("idling", "other-host", None)


async def test_admission_activates_missing_stream_once(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, database: Database
) -> None:
    agent_id, owner, attempt = _agent(db_conn), uuid4(), uuid4()
    assert (
        db_conn.execute(
            "SELECT 1 FROM agent_runtime_streams WHERE agent_id=%s", (agent_id,)
        ).fetchone()
        is None
    )
    first = await admit_hosted_runtime(
        aops_pool, agent_id, "host-test", owner, db=database, admission_attempt_id=attempt
    )
    assert first is not None and first.write_lease is not None
    stream_query = (
        "SELECT active, epoch, context_id, native_history_checkpoint_id "
        "FROM agent_runtime_streams WHERE agent_id=%s"
    )
    saved = db_conn.execute(stream_query, (agent_id,)).fetchone()
    assert saved is not None and saved[:2] == (True, first.write_lease.epoch)
    assert saved[3] is None
    retry = await admit_hosted_runtime(
        aops_pool, agent_id, "host-test", owner, db=database, admission_attempt_id=attempt
    )
    assert retry == first
    assert db_conn.execute(stream_query, (agent_id,)).fetchone() == saved


async def test_admission_is_one_update_that_stamps_the_row(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    agent_id, owner = _agent(db_conn), uuid4()
    incarnation = await admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database)
    assert incarnation is not None
    assert db_conn.execute(
        "SELECT status, runtime_owner, runtime_generation, last_admission_at IS NOT NULL "
        "FROM agents_meta WHERE id=%s",
        (agent_id,),
    ).fetchone() == ("running", owner, incarnation.generation, True)


async def test_admission_does_not_lock_deployment_state(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    agent_id, owner = _agent(db_conn), uuid4()
    try:
        db_conn.execute("SELECT id FROM deployment_state WHERE id = 1 FOR UPDATE")
        admitted = await asyncio.wait_for(
            admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database),
            10,
        )
        assert admitted is not None
    finally:
        db_conn.rollback()


def _marker(db_conn: psycopg.Connection, agent_id: int) -> object:
    row: tuple[object, ...] | None = db_conn.execute(
        "SELECT last_turn_fatal_at FROM agents_meta WHERE id = %s", (agent_id,)
    ).fetchone()
    assert row is not None, f"agents_meta row {agent_id} missing"
    return row[0]


def _set_marker(
    db_conn: psycopg.Connection, agent_id: int, *, minutes_ago: int | None = None
) -> None:
    if minutes_ago is None:
        db_conn.execute(
            "UPDATE agents_meta SET last_turn_fatal_at = NULL WHERE id = %s", (agent_id,)
        )
    else:
        db_conn.execute(
            "UPDATE agents_meta SET last_turn_fatal_at = now() - make_interval(mins => %s) "
            "WHERE id = %s",
            (minutes_ago, agent_id),
        )
    db_conn.commit()


async def test_stamp_turn_fatal_is_monotonic_and_cas_guarded(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id, owner = _agent(db_conn), uuid4()
    incarnation = await admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database)
    assert incarnation is not None

    assert (await stamp_turn_fatal(aops_pool, incarnation)).applied
    first = _marker(db_conn, agent_id)
    assert first is not None

    _set_marker(db_conn, agent_id, minutes_ago=100)
    old_stamp = _marker(db_conn, agent_id)
    assert (await stamp_turn_fatal(aops_pool, incarnation)).applied
    assert _marker(db_conn, agent_id) == old_stamp

    assert await settle_hosted_runtime(
        aops_pool,
        incarnation,
        bus=event_bus,
    )
    assert not (await stamp_turn_fatal(aops_pool, incarnation)).applied

    foreign = RuntimeIncarnation(agent_id, uuid4(), owner)
    assert not (await stamp_turn_fatal(aops_pool, foreign)).applied


async def test_settle_never_touches_the_corpse_marker(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id, owner = _agent(db_conn), uuid4()
    incarnation = await admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database)
    assert incarnation is not None

    _set_marker(db_conn, agent_id, minutes_ago=30)
    assert await settle_hosted_runtime(
        aops_pool,
        incarnation,
        bus=event_bus,
    )
    assert _marker(db_conn, agent_id) is not None

    replacement = await admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database)
    assert replacement is not None
    assert not await settle_hosted_runtime(aops_pool, incarnation, bus=event_bus)
    _set_marker(db_conn, agent_id, minutes_ago=None)
    assert await settle_hosted_runtime(
        aops_pool,
        replacement,
        bus=event_bus,
    )
    assert _marker(db_conn, agent_id) is None


async def test_boot_recovery_idles_only_this_machines_running_rows(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool
) -> None:
    mine, other_owner, elsewhere, parked = (_agent(db_conn) for _ in range(4))
    for agent_id, owner in ((mine, uuid4()), (other_owner, uuid4()), (elsewhere, uuid4())):
        db_conn.execute(
            "UPDATE agents_meta SET status='running', runtime_generation=%s, runtime_owner=%s "
            "WHERE id=%s",
            (uuid4(), owner, agent_id),
        )
    db_conn.execute("UPDATE agents_meta SET machine='other-host' WHERE id=%s", (elsewhere,))
    db_conn.commit()

    assert sorted(await recover_interrupted_turns_at_start(aops_pool, "host-test")) == sorted(
        [mine, other_owner]
    )
    statuses = dict(
        db_conn.execute(
            "SELECT id, status FROM agents_meta WHERE id = ANY(%s)",
            ([mine, other_owner, elsewhere, parked],),
        ).fetchall()
    )
    assert statuses == {
        mine: "idling",
        other_owner: "idling",
        elsewhere: "running",
        parked: "idling",
    }


# meiva:note
# The refusal classifier distinguishes `explain_admission_refusal` can give, refusal facts. Before
# #5666 one log line named two of them, and the day's real refusal — a tripped breaker —
# read as "terminated or placed elsewhere".
async def test_admission_refusal_classifies_the_row_it_reads(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
) -> None:
    elsewhere = _agent(db_conn)
    db_conn.execute("UPDATE agents_meta SET machine = 'another-host' WHERE id = %s", (elsewhere,))
    halted = _agent(db_conn)
    db_conn.execute(
        "UPDATE agents_meta SET permanent_reject_streak = 1, "
        "wake_suppress_reason = 'permanent_provider_reject', "
        "wake_suppressed_until = now() + interval '10 years' WHERE id = %s",
        (halted,),
    )
    healthy = _agent(db_conn)
    db_conn.commit()

    assert (
        await explain_admission_refusal(aops_pool, elsewhere, "host-test")
    ).reason is AdmissionRefusal.PLACED_ELSEWHERE
    refused = await explain_admission_refusal(aops_pool, halted, "host-test")
    assert refused.reason is AdmissionRefusal.BREAKER
    assert refused.streak == 1
    assert refused.suppress_reason == "permanent_provider_reject"
    assert refused.suppressed_until is not None
    # meiva:note
    # The control: an idling row on this host with a clear breaker matches none of the specific causes,
    # so a race reads as a race instead of borrowing another reason's wording.
    assert (
        await explain_admission_refusal(aops_pool, healthy, "host-test")
    ).reason is AdmissionRefusal.OTHER

    assert (
        "hosted elsewhere"
        in (await explain_admission_refusal(aops_pool, elsewhere, "host-test")).describe()
    )
    breaker_text = refused.describe()
    assert "recovery breaker is tripped" in breaker_text
    assert "permanent_reject_streak=1" in breaker_text
    control_text = (await explain_admission_refusal(aops_pool, healthy, "host-test")).describe()
    for other in ("terminated", "hosted elsewhere", "breaker", "streak=", "suppress"):
        assert other not in control_text


async def test_apply_hosted_lifecycle_threads_restart_message_into_resume_note(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    from agent.ownership.hosted import apply_hosted_lifecycle

    agent_id = _agent(db_conn)
    schedule = db_conn.execute(
        "INSERT INTO schedules (name, script, command, machine, owner_agent_id, "
        "trigger_kind, interval_seconds, enabled, status, next_launch_at) "
        "VALUES ('native-restart', 'pass', 'python run.py', 'host-test', %s, 'every', "
        "60, true, 'scheduled', now() + interval '1 hour') RETURNING id, next_launch_at",
        (agent_id,),
    ).fetchone()
    assert schedule is not None
    db_conn.commit()
    incarnation = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert incarnation is not None
    row = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status) "
        "VALUES (%s, %s, 'restart', 'system:restart', 'claimed') RETURNING id",
        (agent_id, "Zhiyuan rolling out #9999"),
    ).fetchone()
    assert row is not None
    db_conn.commit()

    outcome = await apply_hosted_lifecycle(
        aops_pool,
        incarnation,
        resume_turn=True,
    )
    assert outcome is not None and outcome.kind == "restart"
    note_row = db_conn.execute(
        "SELECT content, source, status FROM inbound_messages "
        "WHERE agent_id = %s AND kind = 'system_note'",
        (agent_id,),
    ).fetchone()
    assert note_row is not None
    assert note_row[1:] == ("system:restart", "pending")
    assert "Zhiyuan rolling out #9999" in note_row[0]
    assert db_conn.execute(
        "SELECT enabled, status, next_launch_at FROM schedules WHERE id=%s", (schedule[0],)
    ).fetchone() == (True, "scheduled", schedule[1])


async def test_stamp_turn_fatal_sanitizes_reason_and_survives_settlement(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
) -> None:
    agent_id = _agent(db_conn)
    incarnation = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert incarnation is not None

    proxy_val = "fixture-proxypass"
    bearer_val = "fixture-bearer-123"
    secret_err = (
        "connect failed "
        + "https://"
        + f"proxyuser:{proxy_val}@127.0.0.1:7890 "
        + "Authorization: Bearer "
        + f"{bearer_val} "
        + ("a" * 1200)
    )
    assert (await stamp_turn_fatal(aops_pool, incarnation, reason=secret_err)).applied
    first_at = _marker(db_conn, agent_id)
    stored_reason = db_conn.execute(
        "SELECT last_turn_fatal_reason FROM agents_meta WHERE id = %s", (agent_id,)
    ).fetchone()
    assert stored_reason is not None and stored_reason[0] is not None
    assert isinstance(stored_reason[0], str)
    assert proxy_val not in stored_reason[0]
    assert bearer_val not in stored_reason[0]
    assert "proxyuser:***@127.0.0.1:7890" in stored_reason[0]
    assert len(stored_reason[0]) == 1000

    assert (await stamp_turn_fatal(aops_pool, incarnation, reason="later fatal summary")).applied
    assert _marker(db_conn, agent_id) == first_at
    assert await settle_hosted_runtime(aops_pool, incarnation, bus=event_bus)
    assert db_conn.execute(
        "SELECT status, last_turn_fatal_reason FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone() == ("idling", "later fatal summary")


async def test_admit_clears_stale_exit(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    agent_id = _agent(db_conn)
    db_conn.execute(
        "UPDATE agents_meta SET harness_exit_code = 0, harness_exit_at = now() WHERE id = %s",
        (agent_id,),
    )
    db_conn.commit()
    incarnation = await admit_hosted_runtime(aops_pool, agent_id, "host-test", uuid4(), db=database)
    assert incarnation is not None
    assert db_conn.execute(
        "SELECT harness_exit_code, harness_exit_at FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone() == (None, None)


async def test_repeated_host_restarts_keep_the_latest_undelivered_resume_note(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
) -> None:
    from agent.ownership.hosted import apply_hosted_lifecycle
    from base.deploy.lifecycle.host_exit_message import HOST_RESTART_SOURCE

    agent_id = _agent(db_conn)
    db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,payload) VALUES "
        "(%s,'released','system_note','user','{\"note_tag\":\"lifecycle_release\",\"passive\":true}'), "
        "(%s,'schedules','system_note','system:schedules',"
        '\'{"note_tag":"lifecycle_terminate","passive":true}\')',
        (agent_id, agent_id),
    )
    db_conn.commit()
    owner = uuid4()
    for reason in ("first maintenance", "second maintenance"):
        incarnation = await admit_hosted_runtime(
            aops_pool, agent_id, "host-test", owner, db=database
        )
        assert incarnation is not None
        db_conn.execute(
            "INSERT INTO inbound_messages(agent_id,content,kind,source,status) "
            "VALUES (%s,%s,'restart',%s,'claimed')",
            (agent_id, reason, HOST_RESTART_SOURCE),
        )
        db_conn.commit()
        applied = await apply_hosted_lifecycle(aops_pool, incarnation, resume_turn=True)
        assert applied is not None and applied.kind == "restart"

    notes = db_conn.execute(
        "SELECT payload->>'note_tag', content, status, claimed_at, "
        "payload->>'consumed_without_execution' FROM inbound_messages "
        "WHERE agent_id=%s AND kind='system_note' ORDER BY id",
        (agent_id,),
    ).fetchall()
    release, termination, first, second = notes
    assert release == ("lifecycle_release", "released", "pending", None, None)
    assert termination == ("lifecycle_terminate", "schedules", "pending", None, None)
    assert first[0] == second[0] == "lifecycle_restart"
    assert "first maintenance" in first[1]
    assert "second maintenance" in second[1]
    assert first[2:] == ("done", None, "true")
    assert second[2:] == ("pending", None, None)


@pytest.mark.parametrize(
    ("harness", "second_source", "reserved"),
    [("claude_code", "user", False), ("codex", "agent:42", False), ("codex", "agent:42", True)],
)
async def test_repeated_external_restart_preserves_one_unsent_continuation(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    harness: str,
    second_source: str,
    reserved: bool,
) -> None:
    from psycopg.types.json import Jsonb

    from agent.ownership.hosted import apply_hosted_lifecycle
    from base.agents.incarnation.restart_transition import RestartTransition
    from base.agents.messages.inbound import EXTERNAL_RESERVATION_FIELD

    agent_id = _agent(db_conn)
    _ = db_conn.execute("UPDATE agents_meta SET harness=%s WHERE id=%s", (harness, agent_id))
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status,claimed_at,payload) "
        "VALUES (%s,'previously claimed','system_note','user','claimed',now(),%s), "
        "(%s,'handoff','system_note','system:restart','pending',NULL,%s)",
        (
            agent_id,
            Jsonb({"note_tag": "lifecycle_restart", "restart_continuation": True}),
            agent_id,
            Jsonb({"note_tag": "lifecycle_restart", "restart_continuation": False}),
        ),
    )
    db_conn.commit()
    transition = Jsonb(RestartTransition(harness, {}).payload())
    for source, reason, interrupted in (
        ("user", "first restart", True),
        (second_source, "second restart", False),
    ):
        incarnation = await admit_hosted_runtime(
            aops_pool, agent_id, "host-test", uuid4(), db=database
        )
        assert incarnation is not None
        _ = db_conn.execute(
            "INSERT INTO inbound_messages(agent_id,content,kind,source,status,payload) "
            "VALUES (%s,%s,'restart',%s,'claimed',%s)",
            (agent_id, reason, source, transition),
        )
        db_conn.commit()
        applied = await apply_hosted_lifecycle(aops_pool, incarnation, resume_turn=interrupted)
        assert applied is not None and applied.kind == "restart"
        if reserved and interrupted:
            _ = db_conn.execute(
                "UPDATE inbound_messages SET status='claimed', claimed_at=now(), "
                "payload=payload || jsonb_build_object(%s::text,true) "
                "WHERE agent_id=%s AND status='pending' AND payload->>'restart_continuation'='true'",
                (EXTERNAL_RESERVATION_FIELD, agent_id),
            )
            db_conn.commit()

    rows = db_conn.execute(
        "SELECT status, source, claimed_at, content, payload->>'consumed_without_execution' "
        "FROM inbound_messages WHERE agent_id=%s AND kind='system_note' ORDER BY id",
        (agent_id,),
    ).fetchall()
    claimed, handoff, older, latest = rows
    assert (claimed[0], claimed[2] is not None, claimed[4]) == ("claimed", True, None)
    assert handoff == ("pending", "system:restart", None, "handoff", None)
    assert (older[0], older[1], older[2] is not None) == ("done", "user", reserved)
    assert older[4] == "true"
    assert latest[:3] == ("pending", second_source, None)
    assert "while your turn was unfinished: second restart" in latest[3]
    assert latest[4] is None


@pytest.mark.parametrize(
    ("source", "operator"),
    [
        ("user", True),
        ("agent:42", True),
        ("external_agent:codex", True),
        ("agent:<self>", False),
        ("watcher:1", False),
        ("shell:1", False),
        ("schedule:1", False),
        ("self", False),
        ("system", False),
        ("system:restart", False),
        ("system:maintenance", False),
    ],
)
async def test_claimed_restart_clears_the_breaker_only_for_operator_intent(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    source: str,
    operator: bool,
) -> None:
    from agent.ownership.hosted import apply_hosted_lifecycle
    from base.agents.recovery.breaker import record_permanent_reject_turn

    aid = _agent(db_conn)
    actual_source = f"agent:{aid}" if source == "agent:<self>" else source
    await record_permanent_reject_turn(aops_pool, aid, "billing")
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status) "
        "VALUES(%s,'restart','restart',%s,'claimed')",
        (aid, actual_source),
    )
    db_conn.commit()

    incarnation = await admit_hosted_runtime(aops_pool, aid, "host-test", uuid4(), db=database)
    assert incarnation is not None
    applied = await apply_hosted_lifecycle(aops_pool, incarnation, resume_turn=True)
    assert applied is not None and applied.kind == "restart"
    row = db_conn.execute(
        "SELECT permanent_reject_streak,last_permanent_reject_reason,"
        "wake_suppress_reason,recovery_halted_at IS NULL FROM agents_meta WHERE id=%s",
        (aid,),
    ).fetchone()
    assert row == (
        (0, None, None, True) if operator else (1, "billing", "permanent_provider_reject", False)
    )
    successor = await admit_hosted_runtime(aops_pool, aid, "host-test", uuid4(), db=database)
    assert (successor is not None) is operator


@pytest.mark.parametrize("harness", ["meiva", "codex", "antigravity", "claude_code"])
async def test_empty_agent_refuses_stray_wake_until_first_message(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    harness: str,
) -> None:
    agent_id = _agent(db_conn, pending=False)
    db_conn.execute("UPDATE agents_meta SET harness=%s WHERE id=%s", (harness, agent_id))
    db_conn.commit()
    owner = uuid4()
    assert await admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database) is None
    assert db_conn.execute(
        "SELECT status, runtime_owner, last_admission_at FROM agents_meta WHERE id=%s",
        (agent_id,),
    ).fetchone() == ("idling", None, None)
    assert db_conn.execute(
        "SELECT COUNT(*) FROM audit_events WHERE agent_id=%s AND event_name='status_change'",
        (agent_id,),
    ).fetchone() == (0,)
    assert db_conn.execute(
        "SELECT (SELECT count(*) FROM checkpoints WHERE thread_id=%s), "
        "(SELECT count(*) FROM inbound_messages WHERE agent_id=%s), "
        "(SELECT count(*) FROM agent_runtime_events WHERE agent_id=%s)",
        (str(agent_id), agent_id, agent_id),
    ).fetchone() == (0, 0, 0)

    _ = insert(db_conn, agent_id)
    assert await admit_hosted_runtime(aops_pool, agent_id, "host-test", owner, db=database)
    assert db_conn.execute(
        "SELECT status FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone() == ("running",)
