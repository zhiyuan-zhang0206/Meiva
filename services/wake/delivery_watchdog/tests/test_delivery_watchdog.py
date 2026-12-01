"""`services.wake.delivery_watchdog.daemon` — stale-pending-inbound selection + alerting.

`select_stale_pending` is the daemon's core predicate: chat inbounds still
`pending` past the threshold. `scan_once` adds the once-per-row-while-stuck
alert semantics (a row that flips pending -> claimed -> pending re-alerts).
"""

from __future__ import annotations

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from base.agents.inbox.insert import insert_inbound_message
from base.agents.messages.harness_input_key import HANDBACK_COUNT_FIELD
from base.clock import SYSTEM_TIMERS
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config import settings
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from base.telemetry.tests.capture.event_capture import EmittedEvents
from services.wake.delivery_watchdog.daemon import (
    observe_recovery_halts,
    scan_once,
    select_stale_pending,
)
from services.wake.delivery_watchdog.dead_letter import (
    dead_letter_stale_claimed,
    dead_letter_stale_pending_resurrects,
)

_THRESHOLD_S = 30.0
_DISPATCH_THRESHOLD_S = 1.0
_MAX_DISPATCH_COUNT = 5
_DISPATCH_BACKOFF_STEPS_S = [5.0, 30.0, 120.0, 300.0]
_HOST_STALENESS_S = 120.0


@pytest.fixture
def pool(db_url: str):
    p = ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=2, open=True)
    try:
        yield p
    finally:
        p.close()


def idling_agent(
    db: psycopg.Connection,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    local_machine: MachineIdentityReader,
) -> int:
    """spawn_agent creates the agents_meta row (create_agent does not — that
    is the spawn path's job); the alert filter reads owner status, so tests
    spawn then park the agent 'idling' (same pattern as the heartbeat daemon
    tests)."""
    from base.agents.tests.units import spawn_agent

    aid = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=local_machine,
    )
    with db.cursor() as cur:
        cur.execute("UPDATE agents_meta SET status = 'idling' WHERE id = %s", (aid,))
    db.commit()
    return aid


def terminated_agent(
    db: psycopg.Connection,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    local_machine: MachineIdentityReader,
) -> int:
    aid = idling_agent(
        db,
        model_catalog=model_catalog,
        config_authority=config_authority,
        database_gate=database_gate,
        local_machine=local_machine,
    )
    with db.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET status = 'terminated', termination_source = 'user' "
            "WHERE id = %s",
            (aid,),
        )
    db.commit()
    return aid


def _make_running_agent(
    db: psycopg.Connection,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    local_machine: MachineIdentityReader,
) -> int:
    from base.agents.tests.units import spawn_agent

    aid = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=local_machine,
    )
    with db.cursor() as cur:
        cur.execute("UPDATE agents_meta SET status = 'running' WHERE id = %s", (aid,))
    db.commit()
    return aid


def _insert_old_inbound(
    db: psycopg.Connection,
    agent_id: int,
    *,
    age_s: float,
    database_gate: ProcessDbGate,
    source: str = "user",
) -> int:
    """Insert a chat inbound backdated `age_s` (timestamp-only UPDATE — the
    inbound table has no triggers on created_at). Returns the inbound id."""
    iid = insert_inbound_message(
        db,
        agent_id,
        "stale",
        source=source,
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
        database=Database.from_settings(gate=database_gate),
    )
    with db.cursor() as cur:
        cur.execute(
            "UPDATE inbound_messages SET created_at = now() - make_interval(secs => %s) "
            "WHERE id = %s",
            (age_s, iid),
        )
    db.commit()  # the pool's connections must see the backdate too
    return iid


def _set_host_verdict(
    db: psycopg.Connection,
    *,
    online: bool = True,
    agent_host: bool = True,
    age_s: float = 0.0,
    machine: str | None = None,
    local_machine: MachineIdentityReader,
) -> None:
    """Upsert the `machine_probe` verdict the dispatch host gate reads."""

    name = machine or local_machine.name()
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO machine_probe (machine_name, online, agent_host_online, "
            "consecutive_failures, last_probe_at) "
            "VALUES (%s, %s, %s, 0, now() - make_interval(secs => %s)) "
            "ON CONFLICT (machine_name) DO UPDATE SET online = EXCLUDED.online, "
            "agent_host_online = EXCLUDED.agent_host_online, "
            "consecutive_failures = EXCLUDED.consecutive_failures, "
            "last_probe_at = EXCLUDED.last_probe_at",
            (name, online, agent_host, age_s),
        )
    db.commit()


@pytest.fixture(autouse=True)
def healthy_host_verdict(
    db_conn: psycopg.Connection, *, machine_identity: MachineIdentityReader
) -> None:
    """Normal dispatch condition: a fresh reachable machine with a live host.

    Host-gate tests override the verdict inside the test body."""
    _set_host_verdict(db_conn, local_machine=machine_identity)


class TestSelectStalePending:
    def test_returns_only_chat_pending_older_than_threshold(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        aid = idling_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        old = _insert_old_inbound(db_conn, aid, age_s=_THRESHOLD_S + 5, database_gate=database_gate)
        _insert_old_inbound(
            db_conn, aid, age_s=_THRESHOLD_S - 10, database_gate=database_gate
        )  # fresh — excluded
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO inbound_messages (agent_id, content, kind, source) "
                "VALUES (%s, %s, 'restart', 'system')",
                (aid, "restart requested"),
            )
            cur.execute(
                "UPDATE inbound_messages SET created_at = now() - make_interval(secs => %s) "
                "WHERE kind = 'restart' AND agent_id = %s",
                (_THRESHOLD_S + 5, aid),
            )
        db_conn.commit()
        rows = select_stale_pending(pool, _THRESHOLD_S)
        assert [(r[0], r[2]) for r in rows] == [(old, f"#{aid}")] or [r[0] for r in rows] == [old]

    def test_claimed_or_done_rows_never_stale(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        aid = idling_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        iid = _insert_old_inbound(db_conn, aid, age_s=_THRESHOLD_S + 5, database_gate=database_gate)
        with db_conn.cursor() as cur:
            cur.execute("UPDATE inbound_messages SET status = 'claimed' WHERE id = %s", (iid,))
        db_conn.commit()
        assert select_stale_pending(pool, _THRESHOLD_S) == []

    def test_empty_when_nothing_stale(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        aid = idling_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        _insert_old_inbound(db_conn, aid, age_s=_THRESHOLD_S - 1, database_gate=database_gate)
        assert select_stale_pending(pool, _THRESHOLD_S) == []

    def test_terminated_owner_system_notification_is_not_a_stall(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        # meiva:note
        # A notice-expiry row is queued for a dead owner to read on a later life
        # and is deliberately never woken: pending is its resting state, not a
        # stall.
        aid = terminated_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        _insert_old_inbound(
            db_conn,
            aid,
            age_s=_THRESHOLD_S + 5,
            database_gate=database_gate,
            source="system:question-reply",
        )
        assert select_stale_pending(pool, _THRESHOLD_S) == []

    def test_terminated_owner_agent_chat_is_still_a_stall(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        # meiva:note
        # The legacy owner is idle and its unclaimed chat is a delivery stall.
        aid = terminated_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        iid = _insert_old_inbound(
            db_conn,
            aid,
            age_s=_THRESHOLD_S + 5,
            database_gate=database_gate,
            source="agent:123",
        )
        assert [row[0] for row in select_stale_pending(pool, _THRESHOLD_S)] == [iid]

    def test_idling_owner_system_notification_is_not_a_stall(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        # meiva:note
        # A system notice is not evidence of a lost wake. Measured 2026-10-22 over 3
        # days: of the 229 notices-to-idling-owners pending 1-24h, every one was
        # enqueued during a runtime restart window (the host was gone, so nothing
        # could claim it) and 85% of the whole long tail were notices. Alerts they
        # produced were restart bookkeeping, not a delivery defect.
        aid = idling_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        _insert_old_inbound(
            db_conn,
            aid,
            age_s=_THRESHOLD_S + 5,
            database_gate=database_gate,
            source="system:question-reply",
        )
        assert select_stale_pending(pool, _THRESHOLD_S) == []

    def test_running_owner_queues_are_not_stalls(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        """A chat inbound queued behind a long in-flight turn (owner
        status='running') is normal, not a delivery stall — the turn-end SELECT
        picks it up. Only waiting/terminal owners signal a real stall."""
        aid = idling_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        _insert_old_inbound(db_conn, aid, age_s=_THRESHOLD_S + 5, database_gate=database_gate)
        with db_conn.cursor() as cur:
            cur.execute("UPDATE agents_meta SET status = 'running' WHERE id = %s", (aid,))
        db_conn.commit()
        assert select_stale_pending(pool, _THRESHOLD_S) == []


class TestScanOnce:
    def test_alerts_each_stale_row_once_while_pending(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        aid = idling_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        iid = _insert_old_inbound(db_conn, aid, age_s=_THRESHOLD_S + 5, database_gate=database_gate)

        newly, alerted = scan_once(pool, _THRESHOLD_S, set())
        assert newly == 1
        assert alerted == {iid}

        # Second scan: still stale, already alerted -> no new alerts, no spam.
        newly, alerted = scan_once(pool, _THRESHOLD_S, alerted)
        assert newly == 0
        assert alerted == {iid}

    def test_row_that_leaves_pending_forgets_alert(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        aid = idling_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        iid = _insert_old_inbound(db_conn, aid, age_s=_THRESHOLD_S + 5, database_gate=database_gate)
        _, alerted = scan_once(pool, _THRESHOLD_S, set())

        with db_conn.cursor() as cur:
            cur.execute("UPDATE inbound_messages SET status = 'claimed' WHERE id = %s", (iid,))
        db_conn.commit()
        _, alerted2 = scan_once(pool, _THRESHOLD_S, alerted)
        assert alerted2 == set()

        # And if it comes back to pending (reconcile reset), it re-alerts.
        with db_conn.cursor() as cur:
            cur.execute("UPDATE inbound_messages SET status = 'pending' WHERE id = %s", (iid,))
        db_conn.commit()
        newly, _ = scan_once(pool, _THRESHOLD_S, alerted2)
        assert newly == 1

    def test_alert_writes_unified_event(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
        emitted_events: EmittedEvents,
    ) -> None:
        """The alert emits through the unified emitter: the canonical
        telemetry/delivery_stalled event."""
        aid = idling_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        iid = _insert_old_inbound(db_conn, aid, age_s=_THRESHOLD_S + 5, database_gate=database_gate)
        scan_once(pool, _THRESHOLD_S, set())
        (ev,) = [
            event for event in emitted_events.named("delivery_stalled") if event.agent_id == aid
        ]
        assert ev.category == "telemetry"
        assert ev.event_name == "delivery_stalled"
        assert ev.level == "warning"
        attributes = ev.attributes
        assert attributes["inbound_id"] == iid


@pytest.mark.parametrize(
    ("agent_status", "claimed_status"),
    [("idling", "done"), ("terminated", "done"), ("running", "claimed")],
)
def test_dead_letter_applies_one_idle_claim_timeout_and_preserves_pending_work(
    db_conn: psycopg.Connection,
    pool: ConnectionPool,
    agent_status: str,
    claimed_status: str,
) -> None:
    agent = db_conn.execute("INSERT INTO agents DEFAULT VALUES RETURNING id").fetchone()
    assert agent is not None
    aid = agent[0]
    _ = db_conn.execute("INSERT INTO agents_meta(id,status) VALUES(%s,%s)", (aid, agent_status))
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status,created_at,claimed_at) "
        "VALUES (%s,'stale claim','chat','user','claimed',now() - interval '10 minutes', "
        "now() - interval '10 minutes'), "
        "(%s,'fresh claim','chat','user','claimed',now(),now()), "
        "(%s,'pending work','chat','user','pending',now() - interval '10 minutes',NULL), "
        "(%s,'legacy marker','resurrect','system','pending',now() - interval '10 minutes',NULL)",
        (aid, aid, aid, aid),
    )
    db_conn.commit()

    assert dead_letter_stale_claimed(pool, _THRESHOLD_S) == int(claimed_status == "done")
    assert dead_letter_stale_pending_resurrects(pool, _THRESHOLD_S) == 1
    assert db_conn.execute(
        "SELECT content,status FROM inbound_messages WHERE agent_id = %s ORDER BY id", (aid,)
    ).fetchall() == [
        ("stale claim", claimed_status),
        ("fresh claim", "claimed"),
        ("pending work", "pending"),
        ("legacy marker", "done"),
    ]


def test_delivery_stall_reports_only_chat_that_can_retry_a_halted_owner(
    db_conn: psycopg.Connection,
    pool: ConnectionPool,
) -> None:
    agent = db_conn.execute("INSERT INTO agents DEFAULT VALUES RETURNING id").fetchone()
    assert agent is not None
    aid = agent[0]
    _ = db_conn.execute(
        "INSERT INTO agents_meta(id,status,permanent_reject_streak,recovery_halted_at) "
        "VALUES(%s,'idling',1,now() - interval '10 minutes')",
        (aid,),
    )
    _ = db_conn.execute(
        "INSERT INTO inbound_messages("
        "agent_id,content,kind,source,created_at,recovery_held_at,payload"
        ") VALUES "
        "(%s,'old','chat','user',now() - interval '11 minutes',now() - interval '10 minutes',NULL), "
        "(%s,'handback','chat','user',now() - interval '9 minutes',NULL,"
        "jsonb_build_object(%s::text,1)), "
        "(%s,'watcher','chat','watcher:1',now() - interval '8 minutes',NULL,NULL), "
        "(%s,'shell','chat','shell:1',now() - interval '8 minutes',NULL,NULL), "
        "(%s,'schedule','chat','schedule:1',now() - interval '8 minutes',NULL,NULL), "
        "(%s,'self agent','chat',%s,now() - interval '8 minutes',NULL,NULL), "
        "(%s,'notice','chat','system:update',now() - interval '8 minutes',NULL,NULL)",
        (aid, aid, HANDBACK_COUNT_FIELD, aid, aid, aid, aid, f"agent:{aid}", aid),
    )
    db_conn.commit()
    assert select_stale_pending(pool, _THRESHOLD_S) == []

    raced = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,created_at) "
        "VALUES(%s,'raced-fresh','chat','user',now() - interval '11 minutes') RETURNING id",
        (aid,),
    ).fetchone()
    assert raced is not None
    db_conn.commit()
    assert [stall[0] for stall in select_stale_pending(pool, _THRESHOLD_S)] == [raced[0]]


def test_delivery_stall_legacy_halt_without_stamp_keeps_timestamp_cutoff(
    db_conn: psycopg.Connection,
    pool: ConnectionPool,
) -> None:
    agent = db_conn.execute("INSERT INTO agents DEFAULT VALUES RETURNING id").fetchone()
    assert agent is not None
    aid = agent[0]
    _ = db_conn.execute(
        "INSERT INTO agents_meta(id,status,permanent_reject_streak,last_turn_fatal_at) "
        "VALUES(%s,'idling',1,now() - interval '10 minutes')",
        (aid,),
    )
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,created_at) "
        "VALUES(%s,'pre-legacy-halt','chat','user',now() - interval '11 minutes')",
        (aid,),
    )
    db_conn.commit()
    assert select_stale_pending(pool, _THRESHOLD_S) == []

    fresh = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,created_at) "
        "VALUES(%s,'post-legacy-halt','chat','user',now() - interval '5 minutes') RETURNING id",
        (aid,),
    ).fetchone()
    assert fresh is not None
    db_conn.commit()
    assert [stall[0] for stall in select_stale_pending(pool, _THRESHOLD_S)] == [fresh[0]]


def test_recovery_halt_sample_excludes_legacy_and_terminated_rows_across_phase1_and_phase2(
    db_conn: psycopg.Connection,
    pool: ConnectionPool,
    emitted_events: EmittedEvents,
) -> None:
    _ = db_conn.execute(
        "ALTER TABLE agents_meta ADD COLUMN IF NOT EXISTS display_to_user BOOLEAN NOT NULL DEFAULT TRUE"
    )
    _ = db_conn.execute(
        "INSERT INTO agents(id) VALUES(1),(2),(3),(4),(5),(6),(7),(8),(9),(10),(11),(12)"
    )
    _ = db_conn.execute(
        "INSERT INTO agents_meta("
        "id,status,display_to_user,termination_source,permanent_reject_streak,recovery_halted_at"
        ") VALUES "
        "(1,'idling',TRUE,NULL,1,now() - interval '5 minutes'),"
        "(2,'running',TRUE,NULL,1,now() - interval '5 minutes'),"
        "(3,'idling',FALSE,NULL,1,now() - interval '5 minutes'),"
        "(4,'terminated',FALSE,'user',1,NULL),"
        "(5,'terminated',FALSE,'reaper',1,NULL),"
        "(6,'terminated',FALSE,'exit',1,NULL),"
        "(7,'terminated',FALSE,'launch-confirm',1,NULL),"
        "(8,'terminated',FALSE,'integrity',1,now() - interval '10 minutes'),"
        "(9,'terminated',FALSE,NULL,1,NULL),"
        "(10,'idling',FALSE,'user',1,NULL),"
        "(11,'idling',FALSE,'user',1,now() - interval '20 minutes'),"
        "(12,'idling',FALSE,NULL,1,now() - interval '2 minutes')"
    )
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status,created_at,claimed_at) "
        "VALUES "
        "(11,'bye','terminate','user','done',now() - interval '15 minutes',now() - interval '15 minutes'),"
        "(12,'old bye','terminate','user','done',now() - interval '30 minutes',now() - interval '30 minutes')"
    )
    db_conn.commit()
    observe_recovery_halts(pool)
    observe_recovery_halts(pool)
    events = emitted_events.named("recovery_breaker_active")
    assert [event.attributes for event in events] == [{"count": 4}, {"count": 4}]
    assert all(event.agent_id is None for event in events)

    _ = db_conn.execute(
        "UPDATE agents_meta SET status='idling', display_to_user=FALSE WHERE status='terminated'"
    )
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status,created_at,claimed_at) "
        "VALUES (8,'reaped','terminate','system','done',now() - interval '5 minutes',now() - interval '5 minutes')"
    )
    db_conn.commit()
    observe_recovery_halts(pool)
    assert [event.attributes for event in emitted_events.named("recovery_breaker_active")] == [
        {"count": 4},
        {"count": 4},
        {"count": 4},
    ]

    _ = db_conn.execute(
        "UPDATE agents_meta SET permanent_reject_streak=0, recovery_halted_at=NULL "
        "WHERE id IN (1, 2, 3, 12)"
    )
    db_conn.commit()
    before = len(emitted_events.named("recovery_breaker_active"))
    observe_recovery_halts(pool)
    assert len(emitted_events.named("recovery_breaker_active")) == before
