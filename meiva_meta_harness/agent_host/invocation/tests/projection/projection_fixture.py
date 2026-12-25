"""Shared record-building helpers for external host projection tests."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path,
    record_bound_inputs,
    record_sent_input,
    request_body,
    text_sha256,
)
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.transcript.window import project_record_path
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    request_digest,
)
from meiva_meta_harness.domain.inbox.sqlite_store import insert_inbound
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

AGENT = UUID("0190a000-0000-7000-8000-000000000305")
USER = OriginPrincipal("user:cluster")
NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
CLAUDE_SESSION = "00000000-0000-4000-9000-00000000f01d"
AGY_SESSION = "00000000-0000-4000-8000-00000000f010"
CODEX_SESSION = str(UUID(int=1))
CODEX_TURN_A = str(UUID(int=2))
CODEX_TURN_B = str(UUID(int=3))


def database() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _ = conn.executescript(AGENT_DB.ddl)
    _ = conn.execute("BEGIN")
    return conn


def fact(
    conn: sqlite3.Connection, key: str, text: str = "question", *, agent: UUID = AGENT
) -> tuple[int, str]:
    request = InboundRequest(agent, USER, OperationKey(key), InboxKind.USER, text)
    receipt = insert_inbound(conn, request, digest=request_digest(request))
    return receipt.inbox_id, receipt.inbox_operation_id


def claude_record(home: Path, workspace: Path, rows: list[dict[str, object]]) -> Path:
    path = project_record_path(home, workspace, CLAUDE_SESSION)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def claude_row(
    kind: str,
    uuid: str,
    parent: str | None,
    content: list[dict[str, object]],
    *,
    message_id: str,
    stop_reason: str | None = None,
    timestamp: str = "2026-12-17T00:00:00Z",
    session: str = CLAUDE_SESSION,
    **extra: object,
) -> dict[str, object]:
    message: dict[str, object] = {
        "role": "assistant" if kind == "assistant" else "user",
        "content": content,
    }
    if kind == "assistant":
        message |= {
            "id": message_id,
            "model": "claude-sonnet-5-5",
            "stop_reason": stop_reason,
        }
    row: dict[str, object] = {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": session,
        "isSidechain": False,
        "timestamp": timestamp,
        "message": message,
    }
    row.update(extra)
    return row


def claude_text_row(
    kind: str,
    uuid: str,
    parent: str | None,
    text: str,
    *,
    message_id: str = "",
    stop_reason: str | None = None,
    timestamp: str = "2026-12-17T00:00:00Z",
    session: str = CLAUDE_SESSION,
    **extra: object,
) -> dict[str, object]:
    return claude_row(
        kind,
        uuid,
        parent,
        [{"type": "text", "text": text}],
        message_id=message_id,
        stop_reason=stop_reason,
        timestamp=timestamp,
        session=session,
        **extra,
    )


def claude_turn(
    key: str,
    *,
    answer: str,
    prompt_id: str | None = None,
    timestamp: str = "2026-12-17T00:00:00Z",
    session: str = CLAUDE_SESSION,
) -> list[dict[str, object]]:
    opening = key_uuid(key)
    opening_row = claude_text_row(
        "user", opening, None, "question", timestamp=timestamp, session=session
    )
    if prompt_id is not None:
        opening_row["promptId"] = prompt_id
    return [
        opening_row,
        claude_text_row(
            "assistant",
            f"close-{opening}",
            opening,
            f"MEIVA_DISPLAY_TO_USER\n{answer}",
            message_id=f"msg-{opening}",
            stop_reason="end_turn",
            timestamp=timestamp,
            session=session,
        ),
    ]


def codex_row(kind: str, **payload: object) -> dict[str, object]:
    return {"type": kind, "timestamp": "2026-12-12T00:00:00Z", "payload": payload}


def codex_event(kind: str, **payload: object) -> dict[str, object]:
    return codex_row("event_msg", type=kind, **payload)


def write_codex(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def agy_input_row(key: str, prompt: str, *, step: int = 0) -> dict[str, object]:
    _ = key
    return {
        "step_index": step,
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
        "created_at": "2026-12-12T12:00:00Z",
    }


def agy_planner_row(
    content: str, *, step: int = 1, tool_calls: list[dict[str, object]] | None = None
) -> dict[str, object]:
    row: dict[str, object] = {
        "step_index": step,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "content": content,
        "created_at": "2026-12-12T12:00:01Z",
    }
    if tool_calls is not None:
        row["tool_calls"] = tool_calls
    return row


def write_agy(path: Path, rows: list[dict[str, object]]) -> list[int]:
    offsets: list[int] = []
    data = b""
    for row in rows:
        offsets.append(len(data))
        data += (json.dumps(row) + "\n").encode()
    _ = path.write_bytes(data)
    return offsets


def bind_agy(path: Path, bindings: list[tuple[dict[str, object], int, str]]) -> None:
    ledger = inputs_path(path)
    for row, offset, key in bindings:
        body = request_body(str(row["content"]))
        assert body is not None
        record_sent_input(
            ledger, key=key, min_offset=0, text_sha256=text_sha256(body), image_count=0
        )
        record_bound_inputs(ledger, {offset: BoundInput(key, offset, input_row_digest(row))})
