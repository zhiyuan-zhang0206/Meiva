# meiva:note
# Full lifecycle detail for one selected agent.
#
# Directory cards and the live tree have their own bounded read contract in
# ``base.agents.observation.roster``; detailed question bodies never cross that boundary.


from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TypeGuard
from uuid import UUID

import psycopg
from psycopg import sql
from pydantic import BaseModel

from base.agents.birth.fork_source import LEGACY_PROVIDER_FORK_PREFIX
from base.agents.incarnation.visibility import has_visibility_column
from base.agents.observation.evidence import (
    AgentAvailability,
    AgentObservation,
    availability,
    observation,
)
from base.agents.to_user.delivery.visibility import present_sql, reference_schema
from base.api_contracts.agent_contract import AgentStatus, Harness, LivenessState
from base.api_contracts.question import QuestionSpec
from base.db import Database
from base.db.rows import query_one
from base.host.env.agent_slices import ModelOverrides
from base.lm.catalog import ModelCatalog
from base.log import logger

# Canonical columns + JOIN. last_active_at is the agent's REAL-activity clock
# (agents_meta.last_active_at, written by the agent process on every completed
# LLM turn — agent/graph/llm/node.py) with a spawned_at fallback for brand-new
# rows; last_inbound_at is MAX(inbound_messages.created_at) across all kinds
# (chat / lifecycle / compact all count as "when did anyone last talk to it"),
# with the same fallback. The two diverge exactly for an agent grinding on a
# long single turn — the case where "is it alive" is the real question
# (issue #183). agents JOIN agents_meta on id; t.label is the user-editable
# thread name.
# meiva:note
# questions_awaiting_response is a correlated scalar subquery (a json array —
# json has no equality operator, so it never joins) over the agent's open
# questions (`meiva.ui.ask`) — the bounded "needs response" worklist. The subquery
# and the lateral lookups are per-agent (indexed), so the whole snapshot is
# O(agents), not O(agents x inbound rows).
_FULL_COLS = (
    "a.id, a.spawner, a.fork_source_agent_id, "
    "a.fork_source_checkpoint_id, a.status, "
    "a.spawned_at, "
    "COALESCE(a.last_active_at, a.spawned_at) AS last_active_at, "
    "COALESCE(im.last_inbound_at, a.spawned_at) AS last_inbound_at, "
    "t.label, a.machine, "
    "a.heartbeat_paused_until, "
    "a.liveness_state, a.last_probe_at, "
    "COALESCE("
    "(SELECT json_agg(json_build_object("
    "'id', n.id, 'title', n.title, 'content', n.content, "
    "'created_at', n.created_at, 'question', n.question) ORDER BY n.created_at) "
    "FROM agent_questions n "
    "WHERE n.agent_id = a.id AND n.resolved_at IS NULL), "
    "'[]'::json) AS questions_awaiting_response, "
    "EXISTS (SELECT 1 FROM agent_publications d WHERE d.agent_id=a.id AND {publication} "
    "AND d.id > COALESCE((SELECT seen_id FROM agent_publication_seen WHERE agent_id=a.id), 0)) AS has_unread_user_messages "
    ", a.config_overlay, mp.last_probe_at AS machine_probe_at, "
    "mp.agent_host_online, a.last_admission_at, "
    "a.last_launch_failure_reason, a.last_launch_failure_at, a.birth_config, a.last_launch_attempt_id, a.harness, "
    "a.harness_exit_code, a.harness_exit_at, a.last_turn_fatal_at, a.last_turn_fatal_reason, "
    "a.permanent_reject_streak, a.last_permanent_reject_reason"
)
_FROM = (
    "FROM agents_meta a "
    "JOIN agents t ON t.id = a.id "
    "LEFT JOIN machine_probe mp ON mp.machine_name = a.machine "
    # last_active_at via LATERAL MAX, not a full LEFT JOIN: the plain join
    # multiplied every agent by its inbound row count (50K intermediate rows at
    # 2.7K agents) and forced a GROUP BY on the whole product (audit P1-1). One
    # lateral row per agent — index-only MAX over
    # inbound_messages_agent_id_created_at_idx — keeps select_all O(agents).
    "LEFT JOIN LATERAL ("
    "SELECT MAX(created_at) AS last_inbound_at FROM inbound_messages im "
    "WHERE im.agent_id = a.id"
    ") im ON true "
)
# meiva:note
# Every join above yields at most one row per agent (agents PK, LATERAL MAX),
# and the questions are scalar subqueries — no GROUP BY needed.
_GROUP = ""


# meiva:note
# One open question (`meiva.ui.ask`). The agent snapshot's `questions_awaiting_response` carries
# only the unresolved rows (the "needs response" worklist); this model also serves the per-agent
# inspector panel. `title` is the one-line headline; `content` is the optional detail body.
class OpenQuestion(BaseModel):
    id: int
    title: str
    content: str | None
    created_at: datetime
    question: QuestionSpec


# meiva:note
# Full lifecycle state of one agent.
#
# `status` values: running / idling / terminated.
#
# `spawner` shape: "user" / "agent:<id>" / arbitrary external name — the
# frontend builds a spawn tree from this.
#
# `label` is None when not set; the frontend falls back to `#N`.
#
# `last_active_at` is the agent's real-activity clock (agents_meta column,
# written on every completed LLM turn); `last_inbound_at` is the most
# recent inbound of any kind. They differ exactly for an agent working
# through a long single turn — last_active_at stays current while
# last_inbound_at goes stale (issue #183). Both fall back to
# spawned_at before any activity/inbound. The frontend sorts
# within status groups by last_active_at desc.
#
# `questions_awaiting_response` is the agent's unresolved questions,
# oldest first — empty when it is not waiting on the user.
#
# `supports_vision` describes the effective model, resolved as the agent host
# resolves it (`_effective_model`: overlay over birth stamp over the live
# default).
# It uses `base.lm.factory.model_supports_vision`, the same capability
# lookup as the message API's image-content gate.
class AgentSnapshot(BaseModel):
    agent_id: int
    display_to_user: bool = True
    spawner: str
    fork_source_agent_id: int | None
    fork_source_checkpoint_id: str | None
    status: AgentStatus
    harness: Harness
    spawned_at: datetime
    last_active_at: datetime
    last_inbound_at: datetime
    label: str | None
    machine: str
    supports_vision: bool | None
    llm_model: str | None = None
    reasoning_effort: str | None = None
    config_overlay: dict[str, object] | None = None
    # Gateway-owned liveness projection (Task #1174): 'online' = the machine is
    # meiva:note
    # reachable; 'offline' = machine unreachable (2 consecutive failed
    # status_probe); 'unknown' = the gateway has not judged this row (fresh row /
    # unregistered machine), never evidence of a healthy owner. Written only
    # by the gateway heartbeat daemon's liveness pass; `status` stays lifecycle
    # intent. `last_probe_at` preserves the actual machine observation time.
    liveness_state: LivenessState
    last_probe_at: datetime | None
    last_launch_attempt_id: UUID | None = None
    availability: AgentAvailability | None = None
    observation: AgentObservation | None = None
    questions_awaiting_response: list[OpenQuestion]
    has_unread_user_messages: bool
    heartbeat_paused_until: datetime | None
    # meiva:note
    # How the agent's external harness session ended (task #5616): None while it runs
    # or when nothing was ever recorded — the built-in meiva loop has no CLI child and
    # records nothing, so None there means "not applicable", never "exited cleanly";
    # 0 = the child exited normally; non-zero = it exited abnormally.
    harness_exit_code: int | None = None
    harness_exit_at: datetime | None = None
    # meiva:note
    # Most recent fatal turn timestamp and sanitized error summary since the last
    # completed turn, normal self-termination, or resurrect; NULL when healthy.
    last_turn_fatal_at: datetime | None = None
    last_turn_fatal_reason: str | None = None
    # meiva:note
    # The recovery breaker (`base/agents/recovery/breaker.py`): consecutive provider rejections or
    # harness quota exhaustions since the last completed turn, and the class of the latest one
    # ('quota_exhausted', 'billing', ...). At or above the halt threshold the agent is stopped:
    # nothing automatic wakes it, and a new chat or an operator restart resumes it.
    permanent_reject_streak: int = 0
    last_permanent_reject_reason: str | None = None


def _is_config_map(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, Mapping)


# meiva:note
# A stored configuration map (`config_overlay` / `birth_config`, jsonb): None when unset,
# otherwise a mapping; anything else is corrupt stored configuration.
def _config_map(value: object, name: str) -> Mapping[str, object] | None:
    if value is None:
        return None
    if not _is_config_map(value):
        raise ValueError(f"{name} must be a configuration map")
    return value


# meiva:note
# An agent's merged pin map (`config_overlay` over `birth_config`), read the way the agent host
# reads it: an `llm_model` that is not a model name is corrupt stored configuration and fails the
# read, never reading as an unpinned agent.
def _pins_of(config_overlay: object, birth_config: object) -> dict[str, object]:
    from base.config.agent_pins import resolve_agent_config_pins

    overlay = _config_map(config_overlay, "config_overlay")
    if overlay is not None and "llm_model" in overlay and not isinstance(overlay["llm_model"], str):
        raise ValueError("config_overlay.llm_model must be a model name")
    birth = _config_map(birth_config, "birth_config")
    if birth is not None and "llm_model" in birth and not isinstance(birth["llm_model"], str):
        raise ValueError("birth_config.llm_model must be a model name")
    return resolve_agent_config_pins(overlay, birth)


# meiva:link base/agents/observation/README.md
def agent_supports_vision(
    config_overlay: object,
    birth_config: object,
    *,
    catalog: ModelCatalog | None,
    default_model: str | None = None,
) -> bool | None:
    from base.lm.factory import model_supports_vision

    pins = _pins_of(config_overlay, birth_config)
    if catalog is None:
        return None
    model = _model_of_pins(pins, catalog=catalog, default_model=default_model)
    return model_supports_vision(model, catalog=catalog)


# meiva:note
# The model and reasoning effort an agent's own calls run with, resolved the way its host
# resolves them: a withdrawn model id reads as its registered fallback, and an unpinned effort
# reads as that model's own default rather than a blank — the two facts a reader checks before
# judging a row's behaviour. A subscription harness agent stores the selection its launch probe
# settled, so the same pins answer for it. Both are unknown (`None`) when the model catalog is
# unavailable: the card then says nothing rather than guessing a model.
# meiva:link base/agents/observation/README.md
def agent_model_and_effort(
    config_overlay: object,
    birth_config: object,
    *,
    catalog: ModelCatalog | None,
    default_model: str | None = None,
) -> tuple[str | None, str | None]:
    from base.lm.registry import resolve_setting

    if catalog is None:
        return None, None
    pins = _pins_of(config_overlay, birth_config)
    model = _model_of_pins(pins, catalog=catalog, default_model=default_model)
    effort = resolve_setting(
        "reasoning_effort",
        model=model,
        models=catalog.models,
        explicit=pins.get("reasoning_effort"),
    )
    return model, effort or None


def _model_of_pins(
    pins: Mapping[str, object], *, catalog: ModelCatalog, default_model: str | None = None
) -> str:
    from base.lm.registry import resolve_available_model

    pinned = pins.get("llm_model")
    if not pinned:
        if default_model:
            return resolve_available_model(default_model, models=catalog.models)
        raise ValueError("the agent has no pinned llm_model and no default model is available")
    if not isinstance(pinned, str):
        raise TypeError("the llm_model pin must be a model name")
    return resolve_available_model(pinned, models=catalog.models)


# meiva:note
# The database session's clock (`SELECT clock_timestamp() AS now`).
@dataclass(frozen=True)
class _ClockRow:
    now: datetime


# meiva:note
# Read the current UTC timestamp from the database session.
def db_now(conn: psycopg.Connection) -> datetime:
    row = query_one(conn, _ClockRow, "SELECT clock_timestamp() AS now")
    if row is None:
        raise RuntimeError("clock_timestamp() did not return a timestamp")
    return row.now


# meiva:note
# One `_FULL_COLS` row, a field per selected column. `questions_awaiting_response` is a json
# array and the two configuration maps are jsonb; the reader validates all three.
@dataclass(frozen=True)
class _SnapshotRow:
    id: int
    display_to_user: bool
    spawner: str
    fork_source_agent_id: int | None
    fork_source_checkpoint_id: str | None
    status: str
    spawned_at: datetime
    last_active_at: datetime
    last_inbound_at: datetime
    label: str | None
    machine: str
    heartbeat_paused_until: datetime | None
    liveness_state: str
    last_probe_at: datetime | None
    questions_awaiting_response: object
    has_unread_user_messages: bool
    config_overlay: object
    machine_probe_at: datetime | None
    agent_host_online: bool | None
    last_admission_at: datetime | None
    last_launch_failure_reason: str | None
    last_launch_failure_at: datetime | None
    birth_config: object
    last_launch_attempt_id: UUID | None
    harness: str
    harness_exit_code: int | None
    harness_exit_at: datetime | None
    last_turn_fatal_at: datetime | None
    last_turn_fatal_reason: str | None
    permanent_reject_streak: int
    last_permanent_reject_reason: str | None


def _row_to_snapshot(
    row: _SnapshotRow,
    *,
    catalog: ModelCatalog | None,
    default_model: str | None = None,
    now: datetime,
) -> AgentSnapshot:
    supports_vision = agent_supports_vision(
        row.config_overlay, row.birth_config, catalog=catalog, default_model=default_model
    )
    model, effort = agent_model_and_effort(
        row.config_overlay, row.birth_config, catalog=catalog, default_model=default_model
    )
    checkpoint = row.fork_source_checkpoint_id
    if checkpoint is not None and checkpoint.startswith(LEGACY_PROVIDER_FORK_PREFIX):
        checkpoint = None
    return AgentSnapshot.model_validate(
        {
            "agent_id": row.id,
            "display_to_user": row.display_to_user,
            "last_launch_attempt_id": row.last_launch_attempt_id,
            "spawner": row.spawner,
            "fork_source_agent_id": row.fork_source_agent_id,
            "fork_source_checkpoint_id": checkpoint,
            "status": AgentStatus(row.status),
            "harness": row.harness,
            "spawned_at": row.spawned_at,
            "last_active_at": row.last_active_at,
            "last_inbound_at": row.last_inbound_at,
            "label": row.label,
            "machine": row.machine,
            "heartbeat_paused_until": row.heartbeat_paused_until,
            "liveness_state": row.liveness_state,
            "last_probe_at": row.last_probe_at,
            "questions_awaiting_response": row.questions_awaiting_response,
            "has_unread_user_messages": row.has_unread_user_messages,
            "supports_vision": supports_vision,
            "llm_model": model,
            "reasoning_effort": effort,
            "config_overlay": _config_map(row.config_overlay, "config_overlay"),
            "harness_exit_code": row.harness_exit_code,
            "harness_exit_at": row.harness_exit_at,
            "last_turn_fatal_at": row.last_turn_fatal_at,
            "last_turn_fatal_reason": row.last_turn_fatal_reason,
            "permanent_reject_streak": row.permanent_reject_streak,
            "last_permanent_reject_reason": row.last_permanent_reject_reason,
            "observation": observation(row.machine_probe_at),
            "availability": availability(
                status=row.status,
                host_online=row.agent_host_online,
                probe_at=row.machine_probe_at,
                admission_at=row.last_admission_at,
                now=now,
                launch_failure=(row.last_launch_failure_reason, row.last_launch_failure_at),
            ),
        }
    )


def select_one(
    conn: psycopg.Connection,
    agent_id: int,
    *,
    catalog: ModelCatalog | None,
    default_model: str | None = None,
) -> AgentSnapshot | None:
    """Look up a single agent's snapshot; returns None when the row does not exist."""
    now = db_now(conn)
    visibility = "a.display_to_user" if has_visibility_column(conn) else "TRUE"
    row = query_one(
        conn,
        _SnapshotRow,
        sql.SQL(
            f"SELECT {_FULL_COLS}, {visibility} AS display_to_user {_FROM} WHERE a.id = %s {_GROUP}"
        ).format(
            publication=present_sql("d", expanded=reference_schema(conn)),
        ),
        (agent_id,),
    )
    return (
        _row_to_snapshot(row, catalog=catalog, default_model=default_model, now=now)
        if row is not None
        else None
    )


# meiva:note
# An agent's two stored configuration maps (jsonb), validated by `_config_map`.
@dataclass(frozen=True)
class _PinsRow:
    config_overlay: object
    birth_config: object


def agent_model_target(
    db: Database,
    agent_id: int,
    *,
    fallback: str,
    catalog: ModelCatalog,
    default_model: str | None = None,
) -> tuple[str, ModelOverrides]:
    """The model `agent_id`'s own calls run, withdrawal-resolved, and its tuning pins.

    The agent host's own resolution: `llm_model` is a birth-frozen field, so the
    pin is `config_overlay` over `birth_config` (an agent born under an older
    cluster default keeps its birth model), the live cluster default only when
    neither pins it, and a withdrawn id is served by its registered fallback. The
    `ModelOverrides` are the agent's explicit tuning values (reasoning effort,
    thinking budget, ...) from the same pins, unset ones left to the cluster
    default exactly as `resolve_setting` reads them. A consumer couples to both so
    its requests ride the agent's own model and parameters (hierarchy generation,
    task #4674 — a mismatch silently halves its provider cache hit rate). A failed
    agents_meta read logs a warning and returns `fallback` with no pins —
    generation must not die on a bookkeeping miss.
    """
    from base.config.agent_pins import resolve_agent_config_pins
    from base.db.pooled_session import retryable_connection_error

    row: _PinsRow | None = None
    try:
        for attempt in range(1, 4):
            try:
                with db.connect(autocommit=True) as conn:
                    row = query_one(
                        conn,
                        _PinsRow,
                        "SELECT config_overlay, birth_config FROM agents_meta WHERE id = %s",
                        (agent_id,),
                    )
                break
            except Exception as exc:
                if attempt >= 3 or not retryable_connection_error(exc):
                    raise
    except Exception as exc:
        logger.warning(
            "agent {agent}: effective-model lookup failed ({error!r}); falling back to {model}",
            agent=agent_id,
            error=exc,
            model=fallback,
        )
        return fallback, ModelOverrides.from_pins(None)
    pins = resolve_agent_config_pins(
        _config_map(row.config_overlay if row else None, "config_overlay"),
        _config_map(row.birth_config if row else None, "birth_config"),
    )
    return _model_of_pins(
        pins, catalog=catalog, default_model=default_model
    ), ModelOverrides.from_pins(pins)
