"""Per-agent shell monitor — GET /api/agents/{id}/shell/{sid}.

A tail of one persistent-shell session's terminal output, backing the
shell monitor page. The capture runs on the machine the agent runs on via
the `shell_capture` cluster op — the gateway never touches sessions itself, and
every machine (the gateway's own included) is dialed at its registered ops
URL, so a remote runner's shells are captured exactly like a local one's.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from psycopg_pool import ConnectionPool

from base.db.rows import query_one
from base.host.boundary.json_values import is_object_list
from gateway.http.config import gateway_config, gateway_rpc, gateway_state
from gateway.schemas import ShellCaptureResponse
from ops.cluster import rpc as cluster_rpc

router = APIRouter()

# Valid range for the ?lines= query parameter: protective constants (the
# default *window* is config - display.shell_capture_default_lines). Lower
# bound prevents pathological "only capture 1 line" which is never useful;
# upper bound guards against OOM from an accidental very large number. Both
# are evaluated at import for the Query annotation, so they cannot be
# dynamic (an earlier task exception inventory: KEEP).
_MIN_LINES = 50
_MAX_LINES = 2000

# Per-op deadline for the shell capture. The monitor page polls every 3s; a
# reachable runner answers in milliseconds, and an unreachable one fails the
# connect within this bound (same budget as the roster's status_probe). The
# page keeps showing its last-good capture while the poll errors ("Stale").
_CAPTURE_TIMEOUT_S = 3.0


@router.get("/api/agents/{agent_id}/shell/{session_id}")
async def get_agent_shell(
    agent_id: int,
    session_id: int,
    request: Request,
    lines: Annotated[int | None, Query(ge=_MIN_LINES, le=_MAX_LINES)] = None,
) -> ShellCaptureResponse:
    """Capture the most recent terminal output of one of an agent's persistent
    shells — the data the shell monitor page fetches on demand.

    Dispatches the `shell_capture` op to the machine the agent runs on
    (`agents_meta.machine`, resolved through the `machines` table to that
    host's ops server URL — one uniform path for every machine, the gateway's
    own box included). The runner resolves `session_id` against its live shell
    sessions for the agent, reconstructs the full session name (carrying
    the optional `-<name>` suffix), and captures the last
    `lines` lines. Omit `lines` for the configured default
    (``display.shell_capture_default_lines``, 200 out of the box).

    404 if the agent is unknown (no agents_meta row), if the agent has no live
    shell with that id on its machine, or if the capture fails (the session
    died between the probe and the capture). 503 if the agent's machine's ops
    server is unreachable — the shell may still exist, but this gateway cannot
    reach it right now.
    """
    if lines is None:
        lines = gateway_config(request).display.shell_capture_default_lines
    machine = await asyncio.to_thread(
        _agent_machine_blocking, gateway_state(request).db_pool, agent_id
    )

    try:
        result = await gateway_rpc(request).dispatch_to_machine(
            gateway_state(request).db,
            machine,
            "shell_capture",
            {"agent_id": agent_id, "session_id": session_id, "lines": lines},
            timeout_s=_CAPTURE_TIMEOUT_S,
        )
    except cluster_rpc.ClusterOpUnreachable as exc:
        raise HTTPException(
            status_code=503,
            detail=f"machine {machine!r} ops server unreachable for shell_capture: {exc!s}",
        ) from exc
    except cluster_rpc.ClusterOpFailed as exc:
        # The op ran on the agent's machine and reported failure — the usual
        # cause is "no live shell with that id" (capture_shell's
        # ShellNotFoundError) or the session dying mid-capture. Either way the
        # monitor page gets the same 404 it would on a local miss.
        raise HTTPException(
            status_code=404,
            detail=f"agent {agent_id} shell {session_id} capture failed: {exc.result!r}",
        ) from exc

    created_at = _parse_created_at(result.get("created_at"))
    expires_at, renewals, last_renewed_at = await asyncio.to_thread(
        _shell_ttl_row_blocking,
        gateway_state(request).db_pool,
        agent_id,
        session_id,
    )
    return ShellCaptureResponse(
        agent_id=agent_id,
        session_id=session_id,
        session_name=_capture_text(result.get("session_name"), "session_name"),
        lines=_capture_lines(result.get("lines")),
        created_at=created_at,
        uptime_seconds=_capture_uptime(result.get("uptime_seconds", 0)),
        expires_at=expires_at,
        renewals=renewals,
        last_renewed_at=last_renewed_at,
    )


# meiva:note
# A string field of the capture op's answer, which is decoded JSON from another machine.
def _capture_text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"shell_capture answered a non-string {name}")
    return value


# meiva:note
# The `lines` field of the capture op's answer: a list of strings.
def _capture_lines(value: object) -> list[str]:
    if not is_object_list(value) or not all(isinstance(line, str) for line in value):
        raise TypeError("shell_capture answered a `lines` that is not a list of strings")
    return [line for line in value if isinstance(line, str)]


# meiva:note
# The `uptime_seconds` field of the capture op's answer. The producing side
# (`ShellCaptureResult.uptime_seconds: int = 0`, dumped with `model_dump(mode="json")`) always
# sends the field and always sends an integer, so the caller reads an absent field as the schema
# default 0 and anything that is not an integer (a bool included) is a broken answer from the other
# machine.
def _capture_uptime(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("shell_capture answered an `uptime_seconds` that is not an integer")
    return value


def _parse_created_at(value: object) -> datetime | None:
    """The capture op's launch epoch as a datetime; None when absent/unparsable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


# meiva:note
# A shell session's gateway-owned TTL facts.
@dataclass(frozen=True)
class _ShellTtlRow:
    expires_at: datetime | None
    renewals: int
    last_renewed_at: datetime | None


# meiva:note
# The machine an agent lives on.
@dataclass(frozen=True)
class _MachineRow:
    machine: str


def _shell_ttl_row_blocking(
    pool: ConnectionPool,
    agent_id: int,
    session_id: int,
) -> tuple[datetime | None, int, datetime | None]:
    """The session's TTL facts from `agent_shell_ttls`: (deadline, renewal
    count, last renewal).

    A session without a row has no shell TTL or renewals: (None, 0, None).
    Page and schedule sessions have their own lifecycle and no shell TTL row.
    The table lives in the gateway's own Postgres, so the merge happens here,
    mirroring the inspector's shell list enrichment."""
    with pool.connection() as conn:
        row = query_one(
            conn,
            _ShellTtlRow,
            "SELECT expires_at, renewals, last_renewed_at FROM agent_shell_ttls "
            "WHERE agent_id = %s AND session_id = %s",
            (agent_id, session_id),
        )
    if row is not None:
        return row.expires_at, row.renewals, row.last_renewed_at
    return None, 0, None


def _agent_machine_blocking(pool: ConnectionPool, agent_id: int) -> str:
    """Sync home-machine lookup — via to_thread (404 when unknown)."""
    with pool.connection() as conn:
        row = query_one(
            conn, _MachineRow, "SELECT machine FROM agents_meta WHERE id = %s", (agent_id,)
        )
    if row is None:
        raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
    return row.machine
