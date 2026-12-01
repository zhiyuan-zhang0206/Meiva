from __future__ import annotations

from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from base.agents.incarnation.tests.test_runner_role import grant_runner, runner_url
from base.agents.incarnation.tests.test_runner_role import runner_db as runner_db
from base.agents.to_user.delivery.store import advance_seen, publish
from base.api_contracts.user_delivery import PublishMessage, UserDeliveryMode
from base.db import create_agent
from base.events.notifications.catalog import QUESTION_CATEGORY, UNREAD_CATEGORY
from base.events.notifications.publish import open_question_count, stage_open_questions

NOW = datetime(2026, 11, 11, 4, 0, tzinfo=UTC)


def _agent(conn: psycopg.Connection, label: str | None = "Builder") -> int:
    agent_id = create_agent(conn)
    conn.execute("UPDATE agents SET label = %s WHERE id = %s", (label, agent_id))
    conn.commit()
    return agent_id


def _say(conn: psycopg.Connection, agent_id: int, key: str, content: str | None) -> int:
    message = publish(
        conn,
        agent_id,
        key,
        PublishMessage(content=content, suggestions=[]),
        mode=UserDeliveryMode.SDK,
        created_at=NOW,
    )
    return message.id


def _pushes(conn: psycopg.Connection, agent_id: int) -> list[tuple[str, str, str, str | None]]:
    rows = conn.execute(
        "SELECT action, tag, subject, body FROM notification_events "
        "WHERE agent_id = %s ORDER BY id",
        (agent_id,),
    ).fetchall()
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def test_runner_promotes_hidden_agent_and_stages_notification_with_delivery(runner_db: str) -> None:
    grant_runner(runner_db)
    with psycopg.connect(runner_db, autocommit=True) as conn:
        agent = conn.execute(
            "INSERT INTO agents (label) VALUES ('Builder') RETURNING id"
        ).fetchone()
        assert agent is not None
        agent_id = int(agent[0])
        conn.execute(
            "ALTER TABLE agents_meta ADD COLUMN display_to_user BOOLEAN NOT NULL DEFAULT TRUE"
        )
        conn.execute(
            "INSERT INTO agents_meta (id,status,display_to_user) VALUES (%s,'idling',FALSE)",
            (agent_id,),
        )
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
        assert conn.execute(
            "SELECT display_to_user FROM agents_meta WHERE id=%s", (agent_id,)
        ).fetchone() == (True,)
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


# meiva:note
# The unread round as the cursor defines it: the first output after everything was read alerts, each
# later output only replaces the content of that one push, and reading the newest output retracts it.
# The next output after that is a new round and alerts again.
# meiva:link base/events/notifications/README.md
def test_one_unread_push_per_agent_follows_the_seen_cursor(db_conn: psycopg.Connection) -> None:
    agent_id = _agent(db_conn)
    tag = f"unread:{agent_id}"

    _say(db_conn, agent_id, "a", "first output")
    _say(db_conn, agent_id, "b", "second output")
    newest = _say(db_conn, agent_id, "c", "third output")
    assert _pushes(db_conn, agent_id) == [
        ("alert", tag, "Builder", "first output"),
        ("replace", tag, "Builder", "second output"),
        ("replace", tag, "Builder", "third output"),
    ]

    advance_seen(db_conn, agent_id, newest)
    assert _pushes(db_conn, agent_id)[-1] == ("retract", tag, "Builder", None)

    _say(db_conn, agent_id, "d", "fourth output")
    assert _pushes(db_conn, agent_id)[-1] == ("alert", tag, "Builder", "fourth output")


def test_a_cursor_move_that_leaves_newer_output_unread_keeps_the_push(
    db_conn: psycopg.Connection,
) -> None:
    agent_id = _agent(db_conn)
    first = _say(db_conn, agent_id, "a", "first")
    _say(db_conn, agent_id, "b", "second")

    advance_seen(db_conn, agent_id, first)

    assert [action for action, *_ in _pushes(db_conn, agent_id)] == ["alert", "replace"]


def test_the_title_is_the_agent_display_name_with_the_id_as_fallback(
    db_conn: psycopg.Connection,
) -> None:
    agent_id = _agent(db_conn, label=None)
    _say(db_conn, agent_id, "a", "hello")
    assert _pushes(db_conn, agent_id) == [("alert", f"unread:{agent_id}", f"#{agent_id}", "hello")]


def test_a_replayed_publication_stages_nothing_more(db_conn: psycopg.Connection) -> None:
    agent_id = _agent(db_conn)
    _say(db_conn, agent_id, "same", "hello")
    _say(db_conn, agent_id, "same", "hello")
    assert len(_pushes(db_conn, agent_id)) == 1


def test_declaring_no_update_stages_nothing(db_conn: psycopg.Connection) -> None:
    agent_id = _agent(db_conn)
    _say(db_conn, agent_id, "quiet", None)
    assert _pushes(db_conn, agent_id) == []


def test_the_push_rolls_back_with_the_delivery(db_conn: psycopg.Connection) -> None:
    agent_id = _agent(db_conn)
    _say(db_conn, agent_id, "a", "never committed")
    assert len(_pushes(db_conn, agent_id)) == 1

    db_conn.rollback()

    assert _pushes(db_conn, agent_id) == []


def test_a_stale_switched_off_row_in_user_settings_suppresses_nothing(
    db_conn: psycopg.Connection,
) -> None:
    agent_id = _agent(db_conn)
    db_conn.execute(
        "INSERT INTO user_settings (key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        ("notifications.categories", Jsonb({UNREAD_CATEGORY: False, QUESTION_CATEGORY: False})),
    )

    _say(db_conn, agent_id, "a", "first")
    newest = _say(db_conn, agent_id, "b", "second")
    advance_seen(db_conn, agent_id, newest)
    before = open_question_count(db_conn, agent_id)
    _ask(db_conn, agent_id, "Deploy now?")
    stage_open_questions(db_conn, agent_id, open_before=before)

    assert [(action, tag) for action, tag, *_ in _pushes(db_conn, agent_id)] == [
        ("alert", f"unread:{agent_id}"),
        ("replace", f"unread:{agent_id}"),
        ("retract", f"unread:{agent_id}"),
        ("alert", f"question:agent:{agent_id}"),
    ]


def test_an_agents_questions_are_one_push_that_updates_silently_and_retracts_when_none_remain(
    db_conn: psycopg.Connection,
) -> None:
    agent_id = _agent(db_conn)
    before = open_question_count(db_conn, agent_id)
    _ask(db_conn, agent_id, "Deploy now?")
    stage_open_questions(db_conn, agent_id, open_before=before)
    before = open_question_count(db_conn, agent_id)
    _ask(db_conn, agent_id, "Which region?")
    _ask(db_conn, agent_id, "Which tier?")
    stage_open_questions(db_conn, agent_id, open_before=before)
    before = open_question_count(db_conn, agent_id)
    db_conn.execute(
        "UPDATE agent_questions SET resolved_at=now(), resolution='dismissed' WHERE agent_id=%s",
        (agent_id,),
    )
    stage_open_questions(db_conn, agent_id, open_before=before)
    stage_open_questions(db_conn, agent_id, open_before=0)

    assert _pushes(db_conn, agent_id) == [
        ("alert", f"question:agent:{agent_id}", "Deploy now?", "Builder"),
        ("replace", f"question:agent:{agent_id}", "3 questions awaiting an answer", "Builder"),
        ("retract", f"question:agent:{agent_id}", "Questions answered", "Builder"),
    ]


def _ask(conn: psycopg.Connection, agent_id: int, title: str) -> None:
    conn.execute(
        "INSERT INTO agent_questions (agent_id, title, question) VALUES (%s, %s, %s)",
        (agent_id, title, Jsonb({"type": "text"})),
    )
