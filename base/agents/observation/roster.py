"""Bounded agent directory and live-tree reads.

Cards contain scalar state only. The live tree is one database statement:
current cards plus unique ancestor links, never unrelated terminated rows.
History uses descending-ID keyset pages; no implicit list-all operation exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from pydantic import BaseModel, NonNegativeInt, TypeAdapter

from base.agents.incarnation.visibility import has_visibility_column
from base.agents.observation.activity import ShellCounts, activity_ctes
from base.agents.observation.evidence import (
    AgentAvailability,
    AgentObservation,
    availability,
    observation,
)
from base.agents.observation.snapshot import (
    agent_model_and_effort,
    agent_supports_vision,
    db_now,
)
from base.agents.to_user.delivery.visibility import present_sql, reference_schema
from base.api_contracts.agent_contract import AgentStatus, Harness, LivenessState
from base.db.rows import query_all, query_one
from base.lm.catalog import ModelCatalog

AgentDirectoryScope = Literal["live", "terminated", "all"]


class AgentLineage(BaseModel):
    """Immutable relationship facts needed to walk a visible node's ancestors."""

    agent_id: int
    spawner: str
    fork_source_agent_id: int | None


# meiva:note
# Scalar list state; selected-agent details and question bodies are separate reads.
class AgentCard(AgentLineage):
    display_to_user: bool = True
    active_schedules_count: NonNegativeInt = 0
    active_shells_count: NonNegativeInt = 0
    active_workers_count: NonNegativeInt = 0
    status: AgentStatus
    harness: Harness
    spawned_at: datetime
    last_active_at: datetime
    last_inbound_at: datetime
    label: str | None
    machine: str
    supports_vision: bool | None
    # meiva:note
    # The model and reasoning effort the agent's own calls run with, resolved from its pins at
    # read time so a withdrawn model id and an unpinned effort both read as what the agent will
    # actually use. `None` = the model catalog was unavailable for this read.
    llm_model: str | None
    reasoning_effort: str | None
    liveness_state: LivenessState
    availability: AgentAvailability | None = None
    observation: AgentObservation
    has_pending_question: bool
    has_unread_user_messages: bool = False
    heartbeat_paused_until: datetime | None
    # meiva:note
    # Same three states as the snapshot (task #5616): None = running / never recorded
    # (the built-in meiva loop has no child), 0 = normal exit, non-zero = abnormal.
    harness_exit_code: int | None = None
    harness_exit_at: datetime | None = None


class AgentDirectoryCard(AgentCard):
    permanent_reject_streak: int = 0
    last_permanent_reject_reason: str | None = None


class AgentDirectoryPage(BaseModel):
    """One newest-first directory page; the cursor is the last returned agent ID."""

    agents: list[AgentDirectoryCard]
    next_cursor: int | None


class AgentRoster(BaseModel):
    """A coherent live tree. Ancestors carry links, never historical agent details."""

    agents: list[AgentCard]
    ancestors: list[AgentLineage]


class MeivaWorker(BaseModel):
    id: int
    label: str | None
    status: AgentStatus
    harness: Harness
    last_active_at: datetime
    active: bool
    active_shells_count: NonNegativeInt
    active_workers_count: NonNegativeInt


_RECENT_IDLE_WORKERS = 20


_CARD_COLUMNS = """
    a.id AS agent_id, a.spawner, a.fork_source_agent_id, a.status, a.harness,
    a.harness_exit_code, a.harness_exit_at,
    a.spawned_at,
    COALESCE(a.last_active_at, a.spawned_at) AS last_active_at,
    COALESCE(im.last_inbound_at, a.spawned_at) AS last_inbound_at,
    t.label, a.machine, a.heartbeat_paused_until, a.liveness_state,
    a.config_overlay, a.birth_config,
    mp.last_probe_at AS machine_probe_at, mp.agent_host_online,
    a.last_admission_at,
    a.last_launch_failure_reason, a.last_launch_failure_at,
    attention.has_pending_question,
    deliveries.has_unread_user_messages,
    COALESCE(schedule_counts.count, 0) AS active_schedules_count,
    COALESCE(shell_counts.count, 0) AS active_shells_count,
    COALESCE(worker_counts.count, 0) AS active_workers_count
"""
_CARD_FROM = """
    FROM selected s
    JOIN agents_meta a ON a.id = s.id
    JOIN agents t ON t.id = a.id
    LEFT JOIN machine_probe mp ON mp.machine_name = a.machine
    LEFT JOIN schedule_counts ON schedule_counts.owner_agent_id = a.id
    LEFT JOIN shell_counts ON shell_counts.id = a.id
    LEFT JOIN worker_counts ON worker_counts.parent_id = a.id
    LEFT JOIN LATERAL (
        SELECT MAX(created_at) AS last_inbound_at
        FROM inbound_messages WHERE agent_id = a.id
    ) im ON true
    LEFT JOIN LATERAL (
        SELECT EXISTS (
            SELECT 1 FROM agent_questions
            WHERE agent_id = a.id AND question IS NOT NULL AND resolved_at IS NULL
        ) AS has_pending_question
    ) attention ON true
    LEFT JOIN LATERAL (
        SELECT EXISTS (
            SELECT 1 FROM agent_publications m
            WHERE m.agent_id=a.id AND {publication}
              AND m.id > COALESCE((SELECT seen_id FROM agent_publication_seen WHERE agent_id=a.id), 0)
        ) AS has_unread_user_messages
    ) deliveries ON true
"""
_SCHEDULE_COUNTS = sql.SQL("""
    schedule_counts AS (
        SELECT owner_agent_id, count(*) AS count
        FROM schedules JOIN selected ON selected.id = schedules.owner_agent_id
        WHERE enabled AND status NOT IN ('completed', 'cancelled')
        GROUP BY owner_agent_id
    )
""")

# UNION (not UNION ALL) deduplicates ancestors shared by many live agents and
# terminates even on corrupt cyclic links. Fork-source existence takes priority;
# an absent source falls back to the triggering agent, matching the tree model.
_LIVE_SQL = sql.SQL("""
    WITH RECURSIVE {activity}, selected AS MATERIALIZED (
        SELECT id FROM agents_meta WHERE status <> 'terminated'
    ), {schedules}, lineage AS (
        SELECT a.id, a.spawner, a.fork_source_agent_id
        FROM agents_meta a JOIN selected s ON s.id = a.id
        UNION
        SELECT parent.id, parent.spawner, parent.fork_source_agent_id
        FROM lineage child
        JOIN agents_meta parent ON parent.id = COALESCE(
            (SELECT id FROM agents_meta WHERE id = child.fork_source_agent_id),
            CASE WHEN child.spawner ~ '^agent:[0-9]{{1,19}}$'
                 THEN CASE WHEN substring(child.spawner FROM 7)::numeric <= 9223372036854775807
                      THEN substring(child.spawner FROM 7)::bigint END END
        )
    ), cards AS (
        SELECT {columns}, {visibility} AS display_to_user {source} ORDER BY a.id
    )
    SELECT
        COALESCE((SELECT json_agg(cards) FROM cards), '[]'::json) AS cards,
        COALESCE((SELECT json_agg(links) FROM (
            SELECT id AS agent_id, spawner, fork_source_agent_id FROM lineage
            WHERE id NOT IN (SELECT id FROM selected) ORDER BY id
        ) links), '[]'::json) AS links
""")


def live_sql(conn: psycopg.Connection) -> sql.Composed:
    visibility = "a.display_to_user" if has_visibility_column(conn) else "TRUE"
    return _LIVE_SQL.format(
        columns=sql.SQL(_CARD_COLUMNS),
        source=sql.SQL(_CARD_FROM).format(
            publication=present_sql("m", expanded=reference_schema(conn))
        ),
        visibility=sql.SQL(visibility),
        activity=activity_ctes(sql.SQL(visibility)),
        schedules=_SCHEDULE_COUNTS,
    )


# meiva:note
# The columns of a card row that only feed the derived card fields (supports_vision,
# observation, availability) and are not card fields themselves. The SQL emits them as JSON, so
# the timestamps arrive as ISO strings and are parsed here.
class _CardFacts(BaseModel):
    status: str
    config_overlay: object
    birth_config: object
    machine_probe_at: datetime | None
    agent_host_online: bool | None
    last_admission_at: datetime | None
    last_launch_failure_reason: str | None
    last_launch_failure_at: datetime | None


_FACT_COLUMNS = frozenset(_CardFacts.model_fields) - {"status"}
_CARD_JSON = TypeAdapter(dict[str, object])
_CARD_LIST_JSON = TypeAdapter(list[dict[str, object]])
_LINEAGE_LIST_JSON = TypeAdapter(list[AgentLineage])


# meiva:note
# The two aggregates of `LIVE_SQL`: the current cards and the ancestor links, both json.
@dataclass(frozen=True)
class _LiveRow:
    cards: object
    links: object


# meiva:note
# One directory page row: a single card as json.
@dataclass(frozen=True)
class _CardJsonRow:
    card: object


def _card[CardT: AgentCard](
    card_type: type[CardT],
    data: dict[str, object],
    *,
    catalog: ModelCatalog | None,
    default_model: str | None = None,
    now: datetime,
) -> CardT:
    facts = _CardFacts.model_validate(data)
    card_data = {key: value for key, value in data.items() if key not in _FACT_COLUMNS}
    card_data["supports_vision"] = agent_supports_vision(
        facts.config_overlay,
        facts.birth_config,
        catalog=catalog,
        default_model=default_model,
    )
    card_data["llm_model"], card_data["reasoning_effort"] = agent_model_and_effort(
        facts.config_overlay,
        facts.birth_config,
        catalog=catalog,
        default_model=default_model,
    )
    card_data["observation"] = observation(facts.machine_probe_at)
    card_data["availability"] = availability(
        status=facts.status,
        host_online=facts.agent_host_online,
        probe_at=facts.machine_probe_at,
        admission_at=facts.last_admission_at,
        now=now,
        launch_failure=(facts.last_launch_failure_reason, facts.last_launch_failure_at),
    )
    return card_type.model_validate(card_data)


def select_roster(
    conn: psycopg.Connection,
    *,
    catalog: ModelCatalog | None,
    default_model: str | None = None,
    shell_counts: ShellCounts | None = None,
) -> AgentRoster:
    """Read live cards and their ancestor closure from the same database snapshot."""
    now = db_now(conn)
    row = query_one(conn, _LiveRow, live_sql(conn), (Jsonb(shell_counts or {}),))
    if row is None:
        raise RuntimeError("roster aggregate did not return a row")
    return AgentRoster(
        agents=[
            _card(AgentCard, data, catalog=catalog, default_model=default_model, now=now)
            for data in _CARD_LIST_JSON.validate_python(row.cards)
        ],
        ancestors=_LINEAGE_LIST_JSON.validate_python(row.links),
    )


def _directory_search_id(query: str) -> int | None:
    token = query.removeprefix("#")
    if len(token) > 19 or not token.isascii() or not token.isdecimal():
        return None
    numeric_id = int(token)
    return numeric_id if numeric_id <= 9223372036854775807 else None


def list_directory(
    conn: psycopg.Connection,
    *,
    catalog: ModelCatalog | None,
    scope: AgentDirectoryScope = "live",
    query: str = "",
    before_id: int | None = None,
    limit: int = 100,
    display_to_user: bool | None = None,
    default_model: str | None = None,
    shell_counts: ShellCounts | None = None,
) -> AgentDirectoryPage:
    """Read one bounded page; search matches a label substring or exact numeric ID."""
    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    predicates = {
        "live": sql.SQL("a.status <> 'terminated'"),
        "terminated": sql.SQL("a.status = 'terminated'"),
        "all": sql.SQL("true"),
    }
    conditions = [predicates[scope]]
    visibility = "a.display_to_user" if has_visibility_column(conn) else "TRUE"
    params: list[int | str | bool | Jsonb | None] = [Jsonb(shell_counts or {})]
    if display_to_user is not None:
        conditions.append(sql.SQL(f"{visibility} = %s"))
        params.append(display_to_user)
    if before_id is not None:
        conditions.append(sql.SQL("a.id < %s"))
        params.append(before_id)
    if before_id is not None and not 1 <= before_id <= 9223372036854775807:
        raise ValueError("before_id must be a positive bigint agent ID")
    if len(query) > 200:
        raise ValueError("query must be at most 200 characters")
    query = query.strip()
    if query:
        conditions.append(
            sql.SQL("(position(lower(%s) in lower(COALESCE(t.label, ''))) > 0 OR a.id = %s)")
        )
        params.extend([query, _directory_search_id(query)])
    params.append(limit + 1)
    statement = sql.SQL("""
        WITH RECURSIVE {activity}, selected AS MATERIALIZED (
            SELECT a.id FROM agents_meta a JOIN agents t ON t.id = a.id
            WHERE {where} ORDER BY a.id DESC LIMIT %s
        ), {schedules}
        SELECT row_to_json(cards) AS card FROM (
            SELECT {columns}, {visibility} AS display_to_user {source} ORDER BY a.id DESC
        ) cards
    """).format(
        where=sql.SQL(" AND ").join(conditions),
        activity=activity_ctes(sql.SQL(visibility)),
        schedules=_SCHEDULE_COUNTS,
        columns=sql.SQL(
            _CARD_COLUMNS + ", a.permanent_reject_streak, a.last_permanent_reject_reason"
        ),
        source=sql.SQL(_CARD_FROM).format(
            publication=present_sql("m", expanded=reference_schema(conn))
        ),
        visibility=sql.SQL(visibility),
    )
    now = db_now(conn)
    rows = query_all(conn, _CardJsonRow, statement, params)
    agents = [
        _card(
            AgentDirectoryCard,
            _CARD_JSON.validate_python(row.card),
            catalog=catalog,
            default_model=default_model,
            now=now,
        )
        for row in rows[:limit]
    ]
    return AgentDirectoryPage(
        agents=agents,
        next_cursor=agents[-1].agent_id if len(rows) > limit else None,
    )


def read_meiva_workers(
    conn: psycopg.Connection, agent_id: int, *, shell_counts: ShellCounts
) -> list[MeivaWorker]:
    if not has_visibility_column(conn):
        return []
    statement = sql.SQL("""
        WITH RECURSIVE {activity}, children AS (
            SELECT a.id, t.label, a.status, m.harness,
                COALESCE(m.last_active_at, m.spawned_at) AS last_active_at,
                a.active_shells_count, COALESCE(counts.count, 0) AS active_workers_count,
                active.id IS NOT NULL AS active
            FROM hidden_workers a
            JOIN agents t ON t.id = a.id
            JOIN agents_meta m ON m.id = a.id
            LEFT JOIN active_hidden active ON active.id = a.id
            LEFT JOIN worker_counts counts ON counts.parent_id = a.id
            WHERE a.parent_id = %s
        ), recent_idle AS (
            SELECT * FROM children WHERE NOT active ORDER BY last_active_at DESC, id DESC LIMIT %s
        )
        SELECT * FROM children WHERE active
        UNION ALL SELECT * FROM recent_idle
        ORDER BY active DESC, last_active_at DESC, id DESC
    """).format(activity=activity_ctes(sql.SQL("a.display_to_user")))
    return query_all(
        conn, MeivaWorker, statement, (Jsonb(shell_counts), agent_id, _RECENT_IDLE_WORKERS)
    )
