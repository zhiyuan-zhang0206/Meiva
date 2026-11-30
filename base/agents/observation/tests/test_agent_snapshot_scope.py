from __future__ import annotations

from typing import Any

import psycopg
import pytest
from psycopg import sql

from base.agents.observation import snapshot
from base.agents.observation.roster import AgentCard, list_directory, live_sql, select_roster
from base.config import ConfigBoot, settings
from base.db import Database
from base.db.tests.fakes import fake_database
from base.db.tests.row_fakes import FakeConnection
from base.host.env.agent_slices import ModelOverrides
from base.lm.catalog import ModelCatalog


def seed(conn: psycopg.Connection, rows: list[tuple[int, str, str]]) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO agents (id, label) VALUES (%s, %s)",
            [(r[0], f"Agent {r[0]}") for r in rows],
        )
        cur.executemany("INSERT INTO agents_meta (id, spawner, status) VALUES (%s, %s, %s)", rows)
    conn.commit()


def test_live_roster_preserves_ancestor_closure_without_history_growth(
    model_catalog: ModelCatalog,
    db_conn: psycopg.Connection,
) -> None:
    seed(
        db_conn,
        [
            (1, "user", "idling"),
            (2, "agent:1", "terminated"),
            (3, "agent:2", "running"),
            (4, "agent:2", "idling"),
        ],
    )
    before = select_roster(db_conn, catalog=model_catalog, default_model=settings.lm.llm_model)
    assert [a.agent_id for a in before.agents] == [1, 3, 4]
    assert [a.model_dump() for a in before.ancestors] == [
        {"agent_id": 2, "spawner": "agent:1", "fork_source_agent_id": None}
    ]
    seed(db_conn, [(i, "user", "terminated") for i in range(100, 10_100)])
    after = select_roster(db_conn, catalog=model_catalog, default_model=settings.lm.llm_model)
    before_payload = before.model_dump(mode="json")
    after_payload = after.model_dump(mode="json")
    for payload in (before_payload, after_payload):
        for card in payload["agents"]:
            card["availability"].pop("observed_at")
    assert after_payload == before_payload


def test_ancestor_closure_follows_fork_source_and_deduplicates_cycles(
    model_catalog: ModelCatalog,
    db_conn: psycopg.Connection,
) -> None:
    seed(
        db_conn,
        [
            (1, "agent:2", "terminated"),
            (2, "agent:1", "terminated"),
            (3, "user", "running"),
            (4, "user", "idling"),
        ],
    )
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET fork_source_agent_id=1, fork_source_checkpoint_id='ckpt' WHERE id IN (3,4)"
        )
    roster = select_roster(db_conn, catalog=model_catalog, default_model=settings.lm.llm_model)
    assert [a.agent_id for a in roster.ancestors] == [1, 2]
    assert all(a.fork_source_agent_id == 1 for a in roster.agents)


def test_expanded_visibility_keeps_legacy_and_hidden_rows_addressable(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection
) -> None:
    seed(
        db_conn,
        [(1, "user", "terminated"), (2, "agent:1", "running"), (3, "user", "idling")],
    )
    _ = db_conn.execute(
        "ALTER TABLE agents_meta ADD COLUMN display_to_user BOOLEAN NOT NULL DEFAULT TRUE"
    )
    _ = db_conn.execute("UPDATE agents_meta SET display_to_user = FALSE WHERE id = 3")

    roster = select_roster(db_conn, catalog=model_catalog, default_model=settings.lm.llm_model)
    assert [card.agent_id for card in roster.agents] == [2]
    assert [ancestor.agent_id for ancestor in roster.ancestors] == [1]
    for scope in ("live", "all"):
        page = list_directory(
            db_conn, scope=scope, catalog=model_catalog, default_model=settings.lm.llm_model
        )
        assert {card.agent_id: (card.status, card.display_to_user) for card in page.agents} == {
            1: ("idling", False),
            2: ("running", True),
            3: ("idling", False),
        }
    hidden = list_directory(
        db_conn, scope="terminated", catalog=model_catalog, default_model=settings.lm.llm_model
    )
    assert [card.agent_id for card in hidden.agents] == [3, 1]
    detail = snapshot.select_one(
        db_conn, 1, catalog=model_catalog, default_model=settings.lm.llm_model
    )
    assert detail is not None
    assert (detail.status, detail.display_to_user) == ("idling", False)


def test_directory_is_bounded_searchable_and_cursor_ordered(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection
) -> None:
    seed(db_conn, [(i, "user", "terminated") for i in range(1, 8)])
    first = list_directory(
        db_conn,
        scope="terminated",
        limit=3,
        catalog=model_catalog,
        default_model=settings.lm.llm_model,
    )
    second = list_directory(
        db_conn,
        scope="terminated",
        before_id=first.next_cursor,
        limit=3,
        catalog=model_catalog,
        default_model=settings.lm.llm_model,
    )
    third = list_directory(
        db_conn,
        scope="terminated",
        before_id=second.next_cursor,
        limit=3,
        catalog=model_catalog,
        default_model=settings.lm.llm_model,
    )
    assert [a.agent_id for a in first.agents] == [7, 6, 5]
    assert [a.agent_id for a in second.agents] == [4, 3, 2]
    assert [a.agent_id for a in third.agents] == [1]
    assert third.next_cursor is None
    assert [
        a.agent_id
        for a in list_directory(
            db_conn,
            scope="all",
            query="#3",
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        ).agents
    ] == [3]
    assert [
        a.agent_id
        for a in list_directory(
            db_conn,
            scope="all",
            query="Agent 2",
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        ).agents
    ] == [2]
    live = list_directory(db_conn, catalog=model_catalog, default_model=settings.lm.llm_model)
    assert [card.agent_id for card in live.agents] == list(range(7, 0, -1))
    assert {(card.status, card.display_to_user) for card in live.agents} == {("idling", False)}


def test_question_body_cannot_expand_roster_card(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection
) -> None:
    seed(db_conn, [(1, "user", "idling")])
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO agent_questions (agent_id,title,content,question) VALUES (1,'question',%s,'{\"type\":\"text\"}')",
            ("x" * 1_000_000,),
        )
    card = select_roster(
        db_conn, catalog=model_catalog, default_model=settings.lm.llm_model
    ).agents[0]
    assert card.has_pending_question is True
    assert "questions_awaiting_response" not in AgentCard.model_fields
    assert len(card.model_dump_json()) < 1500


def test_roster_distinguishes_pending_questions_from_resolved_questions(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection
) -> None:
    seed(db_conn, [(1, "user", "running"), (2, "user", "idling")])
    db_conn.execute(
        """
        INSERT INTO agent_questions (agent_id,title,question,resolved_at,resolution)
        VALUES
            (1,'Question','{"type":"text"}',NULL,NULL),
            (2,'Resolved question','{"type":"text"}',now(),'dismissed')
        """
    )
    cards = {
        card.agent_id: card
        for card in select_roster(
            db_conn, catalog=model_catalog, default_model=settings.lm.llm_model
        ).agents
    }
    assert cards[1].has_pending_question is True
    assert cards[2].has_pending_question is False


@pytest.mark.parametrize("limit", [0, 201])
def test_invalid_directory_limit_fails(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection, limit: int
) -> None:
    with pytest.raises(ValueError, match="limit"):
        list_directory(
            db_conn,
            limit=limit,
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        )


@pytest.mark.parametrize("query", ["\u00b2", "\u0661", "9" * 100, "9223372036854775808"])
def test_arbitrary_search_text_cannot_overflow_an_id(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection, query: str
) -> None:
    seed(db_conn, [(1, "user", "idling")])
    assert (
        list_directory(
            db_conn,
            query=query,
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        ).agents
        == []
    )


@pytest.mark.parametrize(
    "spawner", ["agent:" + "9" * 100, "agent:9223372036854775808", "agent:18446744073709551615"]
)
def test_arbitrary_external_spawner_does_not_break_the_roster(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection, spawner: str
) -> None:
    seed(db_conn, [(1, spawner, "idling")])
    roster = select_roster(db_conn, catalog=model_catalog, default_model=settings.lm.llm_model)
    assert roster.agents[0].spawner == spawner
    assert roster.ancestors == []


@pytest.mark.parametrize("before_id", [0, -1, 9223372036854775808, 10**100])
def test_directory_rejects_invalid_cursor(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection, before_id: int
) -> None:
    with pytest.raises(ValueError, match="before_id"):
        list_directory(
            db_conn,
            before_id=before_id,
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        )


def test_roster_attention_skips_resolved_and_unrelated_questions(
    db_conn: psycopg.Connection,
) -> None:
    seed(db_conn, [(90001, "user", "idling")])
    seed(db_conn, [(i, "user", "terminated") for i in range(90002, 90102)])
    with db_conn.cursor() as cur:
        cur.execute("""
            INSERT INTO agent_questions (agent_id,title,question,resolved_at,resolution)
            SELECT 90001,'old','{"type":"text"}',now(),'dismissed'
            FROM generate_series(1,20000)i
        """)
        cur.execute("""
            INSERT INTO agent_questions (agent_id,title,question)
            VALUES (90001,'reply','{"type":"text"}')
        """)
        cur.execute("""
            INSERT INTO agent_questions (agent_id,title,question,resolved_at,resolution)
            SELECT 90002+i%100,'other','{"type":"text"}',now(),'dismissed'
            FROM generate_series(1,20000)i
        """)
        cur.execute("ANALYZE agent_questions")
        cur.execute(sql.SQL("EXPLAIN (ANALYZE, FORMAT JSON) ") + live_sql(db_conn), ("{}",))
        row = cur.fetchone()
        assert row is not None
        plan: dict[str, Any] = row[0][0]["Plan"]

    def visited_questions(node: dict[str, Any]) -> float:
        visited = 0
        if node.get("Relation Name") == "agent_questions":
            visited = (
                node["Actual Rows"]
                + node.get("Rows Removed by Filter", 0)
                + node.get("Rows Removed by Index Recheck", 0)
            ) * node["Actual Loops"]
        return visited + sum(visited_questions(child) for child in node.get("Plans", []))

    assert visited_questions(plan) < 100


def _install_conn(row: tuple[object, ...] | None) -> tuple[Database, FakeConnection]:
    conn = FakeConnection(("config_overlay", "birth_config"), [] if row is None else [row])

    def _connect(**_kwargs: object) -> FakeConnection:
        return conn

    return fake_database(_connect), conn


def test_effective_model_overlay_wins(model_catalog: ModelCatalog) -> None:
    db, conn = _install_conn(({"llm_model": "deepseek-v4-pro"}, {"llm_model": "deepseek-v4-flash"}))
    assert (
        snapshot.agent_model_target(
            db,
            42,
            fallback="fallback-x",
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        )[0]
        == "deepseek-v4-pro"
    )
    ((sql, params),) = conn.statements
    assert "agents_meta" in sql and params == (42,)


def test_effective_model_is_the_birth_stamp_when_there_is_no_overlay(
    model_catalog: ModelCatalog,
) -> None:
    db, _ = _install_conn(({}, {"llm_model": "deepseek-v4-pro"}))
    assert (
        snapshot.agent_model_target(
            db,
            42,
            fallback="fallback-x",
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        )[0]
        == "deepseek-v4-pro"
    )


def test_effective_model_defaults_to_the_fleet_model_without_an_overlay(
    model_catalog: ModelCatalog,
) -> None:
    db, _ = _install_conn(({}, {}))
    assert (
        snapshot.agent_model_target(
            db,
            42,
            fallback="fallback-x",
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        )[0]
        == settings.lm.llm_model
    )


def test_effective_model_defaults_to_the_fleet_model_when_the_row_vanished(
    model_catalog: ModelCatalog,
) -> None:
    db, _ = _install_conn(None)
    assert (
        snapshot.agent_model_target(
            db,
            42,
            fallback="fallback-x",
            catalog=model_catalog,
            default_model=settings.lm.llm_model,
        )[0]
        == settings.lm.llm_model
    )


def test_effective_model_read_failure_returns_the_callers_fallback(
    model_catalog: ModelCatalog,
) -> None:
    def boom(**_kw: object) -> None:
        raise RuntimeError("db down")

    model, overrides = snapshot.agent_model_target(
        fake_database(boom),
        42,
        fallback="fallback-x",
        catalog=model_catalog,
        default_model=settings.lm.llm_model,
    )
    assert model == "fallback-x"
    assert overrides == ModelOverrides.from_pins(None)


def test_model_target_carries_the_agents_tuning_pins(model_catalog: ModelCatalog) -> None:
    db, _ = _install_conn(
        ({"reasoning_effort": "max"}, {"reasoning_effort": "low", "llm_model": "deepseek-v4-pro"})
    )
    model, overrides = snapshot.agent_model_target(
        db,
        42,
        fallback="fallback-x",
        catalog=model_catalog,
        default_model=settings.lm.llm_model,
    )
    assert model == "deepseek-v4-pro"
    assert overrides.reasoning_effort == "max"
    assert overrides.claude_thinking_budget_tokens is None


def test_model_target_without_pins_leaves_every_tuning_field_to_the_cluster_default(
    model_catalog: ModelCatalog,
) -> None:
    db, _ = _install_conn(({}, {}))
    _, overrides = snapshot.agent_model_target(
        db,
        42,
        fallback="fallback-x",
        catalog=model_catalog,
        default_model=settings.lm.llm_model,
    )
    assert overrides == ModelOverrides.from_pins(None)


@pytest.mark.parametrize(
    "overlay,birth",
    [
        ({"llm_model": "deepseek-v4-pro"}, {"llm_model": "deepseek-v4-flash"}),
        ({}, {"llm_model": "deepseek-v4-pro"}),
    ],
)
def test_model_pins_beat_the_cluster_default(
    model_catalog: ModelCatalog, overlay: dict[str, str], birth: dict[str, str]
) -> None:
    db, _ = _install_conn((overlay, birth))
    assert (
        snapshot.agent_model_target(
            db,
            42,
            fallback="fallback-x",
            catalog=model_catalog,
            default_model="deepseek-v4-flash",
        )[0]
        == "deepseek-v4-pro"
    )


def test_model_defaults_follow_independent_live_config_owners(model_catalog: ModelCatalog) -> None:
    first, second = ConfigBoot(), ConfigBoot()
    first.set_field("llm_model", "deepseek-v4-pro")
    second.set_field("llm_model", "deepseek-v4-flash")
    db, _ = _install_conn(({}, {}))

    def read(owner: ConfigBoot) -> str:
        return snapshot.agent_model_target(
            db,
            42,
            fallback="fallback-x",
            catalog=model_catalog,
            default_model=owner.view.lm.llm_model,
        )[0]

    assert read(first) == "deepseek-v4-pro"
    assert read(second) == "deepseek-v4-flash"
    first.set_field("llm_model", "deepseek-v4-flash")
    second.set_field("llm_model", "deepseek-v4-pro")
    assert read(first) == "deepseek-v4-flash"
    assert read(second) == "deepseek-v4-pro"


# meiva:note
# The card carries the model and effort the agent's own calls run with, because a reader judging
# a row's behaviour needs them without opening the inspector: the pin when it has one, the model's
# own default when it does not, and the harness-settled selection of a subscription harness agent
# (which stores what its launch probe resolved).
def test_roster_cards_report_the_effective_model_and_effort(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection
) -> None:
    seed(db_conn, [(1, "user", "idling"), (2, "user", "idling"), (3, "user", "idling")])
    db_conn.execute(
        "UPDATE agents_meta SET config_overlay = "
        "jsonb_build_object('llm_model', 'claude-opus-5', 'reasoning_effort', 'low') WHERE id=2"
    )
    db_conn.execute(
        "UPDATE agents_meta SET birth_config = "
        "jsonb_build_object('llm_model', 'harness-only-id', 'reasoning_effort', 'high') WHERE id=3"
    )
    cards = {
        card.agent_id: card
        for card in select_roster(
            db_conn, catalog=model_catalog, default_model="deepseek-flash"
        ).agents
    }
    assert (cards[1].llm_model, cards[1].reasoning_effort) == (
        "deepseek-flash",
        model_catalog.models["deepseek-flash"].tuning.reasoning_effort,
    )
    assert (cards[2].llm_model, cards[2].reasoning_effort) == ("claude-opus-5", "low")
    assert (cards[3].llm_model, cards[3].reasoning_effort) == ("harness-only-id", "high")


@pytest.mark.parametrize("directory", [False, True])
def test_roster_applies_the_given_default_to_each_unpinned_row(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection, directory: bool
) -> None:
    seed(db_conn, [(1, "user", "idling"), (2, "user", "idling"), (3, "user", "idling")])
    db_conn.execute(
        "UPDATE agents_meta SET config_overlay = jsonb_build_object('llm_model', 'unknown-model') WHERE id=2"
    )
    default = "claude-future-fixture"
    if directory:
        cards = list_directory(
            db_conn, scope="all", catalog=model_catalog, default_model=default
        ).agents
    else:
        cards = select_roster(db_conn, catalog=model_catalog, default_model=default).agents
    assert {card.agent_id: card.supports_vision for card in cards} == {1: True, 2: False, 3: True}


def test_snapshot_birth_pin_beats_the_default_and_a_missing_row_is_none(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection
) -> None:
    seed(db_conn, [(1, "user", "idling")])
    db_conn.execute(
        "UPDATE agents_meta SET birth_config = jsonb_build_object('llm_model', 'deepseek-v4-pro') WHERE id=1"
    )

    default = "deepseek-v4-flash"
    pinned = snapshot.select_one(db_conn, 1, catalog=model_catalog, default_model=default)
    assert pinned is not None
    assert snapshot.select_one(db_conn, 2, catalog=model_catalog, default_model=default) is None


def test_has_unread_user_messages_means_a_delivery_past_the_agents_seen_cursor(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection
) -> None:
    seed(db_conn, [(1, "user", "idling"), (2, "user", "idling"), (3, "user", "idling")])
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO agent_publications (agent_id,source_key,mode,content,suggestions) "
            "VALUES (1,'a','prefix','seen','[]'),(1,'b','prefix','unseen','[]'),"
            "(1,'silent','sdk',NULL,'[]'),(2,'a','prefix','other agent','[]'),"
            "(3,'a','prefix','seen','[]'),(3,'silent','sdk',NULL,'[]')"
        )
        cur.execute(
            "INSERT INTO agent_publication_seen (agent_id, seen_id) "
            "SELECT agent_id, id FROM agent_publications WHERE source_key='a' AND agent_id IN (1,3)"
        )

    def unread() -> dict[int, bool]:
        cards = select_roster(
            db_conn, catalog=model_catalog, default_model=settings.lm.llm_model
        ).agents
        return {card.agent_id: card.has_unread_user_messages for card in cards}

    assert unread() == {1: True, 2: True, 3: False}
    snapshots = {
        agent_id: snapshot.select_one(
            db_conn, agent_id, catalog=model_catalog, default_model=settings.lm.llm_model
        )
        for agent_id in (1, 2, 3)
    }
    assert {
        agent_id: snap.has_unread_user_messages
        for agent_id, snap in snapshots.items()
        if snap is not None
    } == {1: True, 2: True, 3: False}
    db_conn.execute("UPDATE agent_publication_seen SET seen_id = seen_id + 1 WHERE agent_id = 1")
    db_conn.execute(
        "INSERT INTO agent_publication_seen (agent_id, seen_id) "
        "SELECT 2, MAX(id) FROM agent_publications WHERE agent_id = 2"
    )
    assert unread() == {1: False, 2: False, 3: False}


def test_directory_projects_breaker_without_changing_status(
    model_catalog: ModelCatalog, db_conn: psycopg.Connection
) -> None:
    seed(db_conn, [(1, "user", "idling")])
    _ = db_conn.execute(
        "UPDATE agents_meta SET permanent_reject_streak=1, "
        "last_permanent_reject_reason='turn_stalled' WHERE id=1"
    )
    (card,) = list_directory(
        db_conn, catalog=model_catalog, default_model=settings.lm.llm_model
    ).agents
    assert (card.status, card.permanent_reject_streak, card.last_permanent_reject_reason) == (
        "idling",
        1,
        "turn_stalled",
    )
