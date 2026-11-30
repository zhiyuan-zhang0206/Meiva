"""Runner role cases: runner grant matrix."""

from __future__ import annotations

import psycopg
import pytest
from langgraph.checkpoint.postgres import PostgresSaver

from base.agents.incarnation.tests.test_runner_role import (
    exercise_pause_grants,
    exercise_understanding_node_grants,
    exercise_understanding_queue_grants,
    grant_runner,
    identity_url,
    runner_url,
)
from base.agents.incarnation.tests.test_runner_role import (
    runner_db as runner_db,
)


def exercise_epoch_grants(conn: psycopg.Connection, agent_id: int) -> None:
    conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id, seq, harness, switched_by)"
        " VALUES (%s, 0, 'meiva', 'birth')",
        (agent_id,),
    )
    conn.execute(
        "UPDATE agent_harness_epochs SET ended_at = clock_timestamp() WHERE agent_id = %s",
        (agent_id,),
    )
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM agent_harness_epochs WHERE agent_id = %s", (agent_id,))


def test_runner_grant_matrix(runner_db: str) -> None:
    """The design's grant matrix, exercised as meiva_runner over the wire."""
    grant_runner(runner_db)

    # Seed rows as the admin (the gateway side): an agent + its meta + an inbound.
    with psycopg.connect(runner_db, autocommit=True) as conn:
        agent_row = conn.execute(
            "INSERT INTO agents (label) VALUES ('seed') RETURNING id"
        ).fetchone()
        assert agent_row is not None
        agent_id: int = agent_row[0]
        conn.execute(
            "INSERT INTO agents_meta (id, spawner, status) VALUES (%s, 'user', 'idling')",
            (agent_id,),
        )
        inbound_row = conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, source)"
            " VALUES (%s, 'hi', 'system') RETURNING id",
            (agent_id,),
        ).fetchone()
        assert inbound_row is not None
        inbound_id: int = inbound_row[0]

    with psycopg.connect(runner_url(runner_db), autocommit=True) as conn:
        # ── allowed: the audited runner surface ──
        # read surface: SELECT on every table in public
        assert conn.execute("SELECT * FROM agents").fetchone() is not None
        granted_row = conn.execute(
            "SELECT count(*) FROM information_schema.table_privileges"
            " WHERE grantee = 'meiva_runner' AND privilege_type = 'SELECT'"
        ).fetchone()
        assert granted_row is not None
        granted: int = granted_row[0]
        assert granted >= 4, "SELECT must be granted on the seeded tables"

        # inbound claim (SELECT + UPDATE) ...
        conn.execute("UPDATE inbound_messages SET status = 'claimed' WHERE id = %s", (inbound_id,))
        # ... and self-lifecycle inbounds: meiva.self.terminate / restart / compact
        # insert their OWN rows from the runner process (NOT via the gateway API)
        # — e2e caught the missing INSERT: a self-terminate whose inbound could
        # not land left the agent 'running' forever.
        conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source)"
            " VALUES (%s, 'bye', 'terminate', 'self')",
            (agent_id,),
        )
        # agents_meta status/liveness (SELECT + UPDATE; INSERT stays with spawn)
        conn.execute("UPDATE agents_meta SET status = 'idling' WHERE id = %s", (agent_id,))
        exercise_epoch_grants(conn, agent_id)
        # agents is gateway-written only: labels go through the gateway API
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE agents SET label = 'me' WHERE id = %s", (agent_id,))
        # meiva:note
        # Persistent-shell ownership stays with the runner through terminal
        # cleanup: it creates and renews TTL rows, then deletes only rows whose
        # local PTY close returned a definitive result.
        # meiva:link docs/history/2026-11-17/persistent-shell-lifecycle.md
        assert conn.execute(
            "SELECT has_table_privilege(current_user, 'agent_shell_ttls', 'DELETE')"
        ).fetchone() == (True,)
        conn.execute(
            "INSERT INTO agent_shell_ttls (agent_id, session_id, expires_at) "
            "VALUES (%s, 7, now() + interval '1 hour')",
            (agent_id,),
        )
        conn.execute(
            "UPDATE agent_shell_ttls SET expires_at = now() + interval '2 hours' "
            "WHERE agent_id = %s AND session_id = 7",
            (agent_id,),
        )
        conn.execute(
            "DELETE FROM agent_shell_ttls WHERE agent_id = %s AND session_id = 7",
            (agent_id,),
        )
        # meiva.self.pause_heartbeat: the pause trail (SELECT the previous
        # window + INSERT the new row — regression for an earlier task, where the
        # table shipped without a runner grant and every pause_heartbeat
        # INSERT failed with InsufficientPrivilege)
        exercise_pause_grants(conn, agent_id)
        # the understanding-layer build (INSERT + UPDATE + SELECT; the manual
        # first-run / ad-hoc regeneration path runs from the runner side —
        # an earlier task)
        exercise_understanding_node_grants(conn, agent_id)
        # the chunk-triggered understanding queue (INSERT + UPDATE + SELECT)
        exercise_understanding_queue_grants(conn, agent_id)
        # machine_units register_self (INSERT + UPDATE + SELECT)
        conn.execute("INSERT INTO machine_units (machine_name, home) VALUES ('m1', '/h1')")
        conn.execute("UPDATE machine_units SET url = 'http://m1' WHERE machine_name = 'm1'")
        # meiva:note
        # The runner service chain (prod-deploy finding, #2599 follow-up): `meiva start`
        # register_self recomputes the machines row (INSERT ON CONFLICT DO UPDATE), and
        # the ops server dedupes inbound /ops calls.
        conn.execute(
            "INSERT INTO machines (name, gateway_url, role, up_since_at)"
            " VALUES ('m1', 'http://gw', ARRAY['agent-runner'], now())"
            " ON CONFLICT (name) DO UPDATE SET up_since_at = EXCLUDED.up_since_at"
        )
        conn.execute(
            "INSERT INTO api_idempotency (key, method, path, response_body)"
            " VALUES ('k1', 'ops', '/p', '{}'::jsonb)"
        )
        conn.execute("UPDATE api_idempotency SET op_status = 'ok' WHERE key = 'k1'")
        conn.execute("DELETE FROM api_idempotency WHERE key = 'k1'")
        assert (
            conn.execute("SELECT 1 FROM machine_units WHERE machine_name = 'm1'").fetchone()
            is not None
        )
        # checkpoint tables: full CRUD (LangGraph state)
        conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint, metadata)"
            " VALUES ('t1', 'c1', '{}'::jsonb, '{}'::jsonb)"
        )
        conn.execute("UPDATE checkpoints SET type = 'x' WHERE thread_id = 't1'")
        assert (
            conn.execute("SELECT checkpoint_id FROM checkpoints WHERE thread_id = 't1'").fetchone()
            is not None
        )
        conn.execute(
            "INSERT INTO checkpoint_blobs (thread_id, channel, version, type, blob)"
            " VALUES ('t1', 'ch', 'v1', 'json', NULL)"
        )
        conn.execute(
            "INSERT INTO checkpoint_writes (thread_id, checkpoint_id, task_id, idx,"
            " channel, type, blob) VALUES ('t1', 'c1', 'task', 0, 'ch', 'json', '\\x00'::bytea)"
        )
        conn.execute("DELETE FROM checkpoints WHERE thread_id = 't1'")

        # Agent-boot DDL: PostgresSaver.setup() issues CREATE TABLE IF NOT EXISTS,
        # which Postgres refuses for a role without CREATE on the schema — even on
        # existing tables (verified on PG 17). That refusal is the DESIGNED
        # behavior (any DDL must fail under meiva_runner); install + gateway start
        # own setup(), while agent boot and checkpoint reads only use CRUD.
        with (
            pytest.raises(psycopg.errors.InsufficientPrivilege),
            PostgresSaver.from_conn_string(runner_url(runner_db)) as saver,
        ):
            saver.setup()

        # ── denied: the 2026-08-12 pollution surface ──
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO agents (label) VALUES ('pollution')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO agents_meta (id, spawner) VALUES (999, 'user')")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE TABLE runner_must_not_ddl (id int)")


def test_runner_appends_visible_deliveries_without_rewriting_history(runner_db: str) -> None:
    grant_runner(runner_db)
    with psycopg.connect(runner_db, autocommit=True) as conn:
        row = conn.execute("INSERT INTO agents DEFAULT VALUES RETURNING id").fetchone()
        assert row is not None
        agent_id = row[0]
    with psycopg.connect(runner_url(runner_db), autocommit=True) as conn:
        for _ in range(2):
            conn.execute(
                "INSERT INTO agent_publications (agent_id,source_key,mode,content,suggestions) "
                "VALUES (%s,'reply:1','prefix','Done','[]') "
                "ON CONFLICT (agent_id,source_key) DO NOTHING",
                (agent_id,),
            )
        assert conn.execute(
            "SELECT content FROM agent_publications WHERE agent_id=%s", (agent_id,)
        ).fetchall() == [("Done",)]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "UPDATE agent_publications SET content='rewritten' WHERE agent_id=%s", (agent_id,)
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM agent_publications WHERE agent_id=%s", (agent_id,))
        for statement in (
            "INSERT INTO agent_publication_seen (agent_id, seen_id) VALUES (%s, 1)",
            "UPDATE agent_publication_seen SET seen_id=2 WHERE agent_id=%s",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement, (agent_id,))


def test_runner_reads_but_cannot_write_deployment_state(runner_db: str) -> None:
    """The version gate row is readable by runners and writable only by the gateway."""
    grant_runner(runner_db)

    with psycopg.connect(runner_url(runner_db), autocommit=True) as conn:
        row = conn.execute("SELECT min_code_version FROM deployment_state WHERE id = 1").fetchone()
        assert row is not None
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE deployment_state SET min_code_version = 0 WHERE id = 1")


def test_read_grant_reaches_a_table_created_after_provisioning(runner_db: str) -> None:
    """A table a LATER migration creates is still readable by the runner role.

    `test_runner_grant_matrix` cannot reach this: its fixture applies all of
    `schema.sql` before provisioning, so every table existed at grant time.
    The live order is the reverse — install grants once, then migrations keep
    creating tables, and `GRANT SELECT ON ALL TABLES` is a point-in-time loop:
    without the `ALTER DEFAULT PRIVILEGES` beside it every later table stayed
    invisible to `meiva_runner` (found on `20260820T175737`, the first
    post-baseline migration to CREATE a table).
    """
    grant_runner(runner_db)

    # ... and then a migration creates a table, as the cluster's main identity.
    with psycopg.connect(identity_url(runner_db), autocommit=True) as conn:
        conn.execute("CREATE TABLE post_provision_table (id int PRIMARY KEY)")
        conn.execute("CREATE TABLE post_provision_serial (id bigserial PRIMARY KEY, v int)")

    with psycopg.connect(runner_url(runner_db), autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM post_provision_table").fetchone() == (0,)
        # The sequence half of the same policy: a BIGSERIAL table added later
        # must also carry USAGE on its owning sequence, or the first runner
        # INSERT into it fails on the sequence rather than the table.
        assert conn.execute("SELECT last_value FROM post_provision_serial_id_seq").fetchone() == (
            1,
        )


def test_pause_log_write_grant_reaches_a_cluster_born_before_the_table(
    runner_db: str,
) -> None:
    """an earlier Task regression: a cluster born BEFORE heartbeat_pause_log existed.

    Fresh-birth coverage lives in `test_runner_grant_matrix`. The prod shape
    is the reverse: the cluster was born, THEN the migration created the
    table — and the runner's write grant for it is a per-table entry in
    the runner group's matrix, so nothing covered the new table until the
    start-path refresh re-ran the grant layer, and the fleet-wide
    `pause_heartbeat` INSERT failed with InsufficientPrivilege.
    """
    grant_runner(runner_db)

    # Simulate a cluster born BEFORE the pause table existed: the fixture's
    # fresh schema already carries it, so drop it first; the "migration" then
    # creates it AS the main identity (the role the migration applier dials —
    # the default privileges key on it).
    with psycopg.connect(runner_db, autocommit=True) as conn:
        conn.execute("DROP TABLE heartbeat_pause_log")
    with psycopg.connect(identity_url(runner_db), autocommit=True) as conn:
        agent_row = conn.execute(
            "INSERT INTO agents (label) VALUES ('seed') RETURNING id"
        ).fetchone()
        assert agent_row is not None
        agent_id: int = agent_row[0]
        conn.execute(
            "CREATE TABLE heartbeat_pause_log ("
            "  id BIGSERIAL PRIMARY KEY,"
            "  agent_id BIGINT NOT NULL REFERENCES agents(id),"
            "  duration_s DOUBLE PRECISION NOT NULL,"
            "  created_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )

    # Before the refresh: SELECT works (default privileges / point-in-time
    # loop), INSERT is denied — exactly the prod symptom.
    with psycopg.connect(runner_url(runner_db), autocommit=True) as conn:
        conn.execute("SELECT count(*) FROM heartbeat_pause_log")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO heartbeat_pause_log (agent_id, duration_s) VALUES (%s, 1800)",
                (agent_id,),
            )

    # The start-path refresh (ensure_groups) re-runs the grant layer with the
    # table now present.
    grant_runner(runner_db)
    with psycopg.connect(runner_url(runner_db), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO heartbeat_pause_log (agent_id, duration_s) VALUES (%s, 1800)",
            (agent_id,),
        )
        row = conn.execute("SELECT count(*) FROM heartbeat_pause_log").fetchone()
    assert row == (1,)


def test_understanding_queue_insert_grant_reaches_a_cluster_born_before_the_entry(
    runner_db: str,
) -> None:
    """A cluster whose runner surface predates the understanding queue's INSERT entry
    would fail every enqueue with InsufficientPrivilege until the start-path refresh
    re-runs the grant layer."""
    grant_runner(runner_db)
    with psycopg.connect(runner_db, autocommit=True) as conn:
        conn.execute("REVOKE INSERT ON understanding_chunk_jobs FROM meiva_runner")

    with (
        psycopg.connect(runner_url(runner_db), autocommit=True) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        exercise_understanding_queue_grants(conn, 880_040)

    grant_runner(runner_db)
    with psycopg.connect(runner_url(runner_db), autocommit=True) as conn:
        exercise_understanding_queue_grants(conn, 880_040)


def test_runner_marks_a_delivery_but_cannot_rewrite_it(runner_db: str) -> None:
    grant_runner(runner_db)
    with psycopg.connect(runner_db, autocommit=True) as conn:
        row = conn.execute(
            "INSERT INTO notification_events (category, subject, importance) "
            "VALUES ('core.needs_input', 'needs input', 'high') RETURNING id"
        ).fetchone()
        assert row is not None
        notification_id = int(row[0])
    with psycopg.connect(runner_url(runner_db), autocommit=True) as conn:
        conn.execute(
            "UPDATE notification_events SET announced_at = now() "
            "WHERE id = %s AND announced_at IS NULL",
            (notification_id,),
        )
        assert conn.execute(
            "SELECT announced_at IS NOT NULL FROM notification_events WHERE id = %s",
            (notification_id,),
        ).fetchone() == (True,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "UPDATE notification_events SET subject = 'rewritten' WHERE id = %s",
                (notification_id,),
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM notification_events WHERE id = %s", (notification_id,))


# meiva:note
# The hosted runtime writes a delivery to the user and stages its notification in one transaction:
# it must read the agent's label, the category switches and the seen cursor, and insert the
# notification row, with no grant beyond the existing runner surface.
# meiva:link base/events/notifications/README.md
def test_runner_stages_the_unread_notification_with_its_delivery(runner_db: str) -> None:
    from datetime import UTC, datetime

    from base.agents.to_user.delivery.store import publish
    from base.api_contracts.user_delivery import PublishMessage, UserDeliveryMode

    grant_runner(runner_db)
    with psycopg.connect(runner_db, autocommit=True) as conn:
        agent = conn.execute(
            "INSERT INTO agents (label) VALUES ('Builder') RETURNING id"
        ).fetchone()
        assert agent is not None
        agent_id = int(agent[0])
    with psycopg.connect(runner_url(runner_db)) as conn:
        for key, content in (("a", "first"), ("b", "second")):
            publish(
                conn,
                agent_id,
                key,
                PublishMessage(content=content, suggestions=[]),
                mode=UserDeliveryMode.SDK,
                created_at=datetime(2026, 11, 11, tzinfo=UTC),
            )
        conn.commit()
        rows = conn.execute(
            "SELECT action, tag, subject, body FROM notification_events "
            "WHERE agent_id = %s ORDER BY id",
            (agent_id,),
        ).fetchall()
    assert rows == [
        ("alert", f"unread:{agent_id}", "Builder", "first"),
        ("replace", f"unread:{agent_id}", "Builder", "second"),
    ]


def test_timeline_convergence_preserves_reader_and_writer_columns(runner_db: str) -> None:
    grant_runner(runner_db)
    with psycopg.connect(runner_db) as conn:
        row = conn.execute(
            """
            SELECT has_table_privilege('meiva_gateway','agent_runtime_events','SELECT'),
                   has_table_privilege('meiva_gateway','agent_runtime_events','INSERT'),
                   has_table_privilege('meiva_gateway','agent_runtime_effects','SELECT'),
                   has_table_privilege('meiva_runner','agent_runtime_events','INSERT'),
                   has_table_privilege('meiva_runner','agent_runtime_events','UPDATE'),
                   has_column_privilege('meiva_runner','agent_runtime_streams','active','UPDATE'),
                   has_column_privilege('meiva_runner','agent_runtime_streams','last_seq','UPDATE'),
                   has_column_privilege('meiva_runner','agent_runtime_effects','state','UPDATE'),
                   has_column_privilege('meiva_runner','agent_runtime_effects','receipt_digest','UPDATE')
            """
        ).fetchone()
    assert row == (True, False, False, True, False, False, True, True, False)
