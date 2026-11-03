"""Public agent-scoped session handles over the durable impersonation store."""

from typing import NotRequired

from psycopg.rows import dict_row

from base.agents import impersonation as control
from base.agents.impersonation.history import PublicSession, public_session, resolve
from base.agents.impersonation.status import parse_lease
from base.api_contracts.caller_identity import CallerIdentity
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.events.live.bus import EventBus


# meiva:note
# The new session as `public_session` shows it, plus the relay's scoped credential once when the
# relay runs inside the controller's own session.
class RequestedSession(PublicSession):
    relay_token: NotRequired[str]


def request(
    db: Database,
    bus: EventBus,
    agent_id: int,
    *,
    authority: ConfigAuthority,
    name: str,
    executor_name: str,
    provider: str,
    process_metadata: dict[str, object],
    ttl_seconds: int = 3600,
    reason: str = "",
    thread_id: str | None = None,
    codex_remote: str | None = None,
    batch_window_seconds: int = 0,
    local_machine: str,
) -> RequestedSession:
    """Request an automatic safe-boundary takeover; return credentials once.

    ``batch_window_seconds`` is the relay's routine-message merge window (see
    ``control.request``): 0, the default, delivers routine arrivals immediately;
    1..300 coalesces them into one hint per window while user chat and cancel
    always hint immediately (validated 0..300; an earlier task exception inventory).
    """
    result = control.request(
        db,
        bus,
        agent_id,
        caller=CallerIdentity(kind="external_agent", subject=provider),
        authority=authority,
        name=name,
        executor_name=executor_name,
        process_metadata=process_metadata,
        ttl_seconds=ttl_seconds,
        reason=reason,
        relay_provider=provider,
        relay_thread_id=thread_id,
        relay_codex_remote=codex_remote,
        relay_batch_window_seconds=batch_window_seconds,
        local_machine=local_machine,
    )
    if "relay_token" in result:
        return RequestedSession(**public_session(result), relay_token=result["relay_token"])
    return RequestedSession(**public_session(result))


def list_sessions(
    db: Database, agent_id: int, *, before: int | None = None, limit: int = 100
) -> list[PublicSession]:
    """Page permanent history newest first; IDs are never reused.

    ``limit`` is one page (default 100, validated 1..1000); pass ``before``
    to read rows older than that session id.
    """
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be from 1 through 1000")
    with db.connect() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT * FROM agent_impersonations WHERE agent_id=%s "
            "AND (%s::bigint IS NULL OR session_id<%s) ORDER BY session_id DESC LIMIT %s",
            (agent_id, before, before, limit),
        )
        return [public_session(parse_lease(row)) for row in cur.fetchall()]


def private_id(
    db: Database,
    agent_id: int,
    session_id: int,
    *,
    local_machine: str,
) -> str:
    """Resolve one exact agent/session pair; no global integer lookup."""
    return str(
        resolve(
            db,
            agent_id,
            session_id,
            local_machine=local_machine,
        )["id"]
    )
