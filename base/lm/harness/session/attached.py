from __future__ import annotations

import json
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal, Protocol

from base.lm.harness.session.transcript import RawRow
from base.lm.harness.session.transcript.entries import (
    AnyEntry,
    Failure,
    HumanInput,
    Interrupt,
    Reasoning,
    ToolCall,
    ToolResult,
    ToolStatus,
    TurnEnd,
)

WorkStepKind = Literal["agent_reasoning", "agent_code", "code_output"]

_DEFAULT_MAX_PAYLOAD_CHARS: Final[int] = 4000
_DISPLAY_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {"display_to_user", "mcp_meiva-cluster_display_to_user"}
)


def is_user_display_tool(name: str) -> bool:
    return name in _DISPLAY_TOOL_NAMES or name.endswith("_display_to_user")


def _utc_iso(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _subtract_ms(end_iso: str | None, duration_ms: int | None) -> str | None:
    if end_iso is None or duration_ms is None or duration_ms <= 0:
        return end_iso
    parsed = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
    return (
        (parsed - timedelta(milliseconds=duration_ms))
        .astimezone(UTC)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


@dataclass(frozen=True, slots=True)
class AttachedSubagent:
    external_id: str
    label: str | None = None
    status: Literal["running", "idling"] = "running"
    started_at: str | None = None
    last_active_at: str | None = None
    active_workers_count: int = 0


@dataclass(frozen=True, slots=True)
class AttachedSessionState:
    session_id: str
    run_state: str
    summary: str | None = None
    update_time: str | None = None
    subagents: tuple[AttachedSubagent, ...] = ()


@dataclass(frozen=True, slots=True)
class WakeReceipt:
    session_id: str
    client_message_id: str
    accepted: bool = True
    rpc_result: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ProjectedWorkStep:
    item_id: str
    kind: WorkStepKind
    payload: str
    source: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    activity_pending: bool | None = None

    def to_wire(self) -> dict[str, object]:
        out: dict[str, object] = {
            "item_id": self.item_id,
            "kind": self.kind,
            "payload": self.payload,
        }
        if self.source is not None:
            out["source"] = self.source
        if self.created_at is not None:
            out["created_at"] = self.created_at
        if self.started_at is not None:
            out["started_at"] = self.started_at
        if self.ended_at is not None:
            out["ended_at"] = self.ended_at
        if self.activity_pending is not None:
            out["activity_pending"] = self.activity_pending
        return out


class AttachedRuntimeAdapter(Protocol):
    @property
    def provider(self) -> str: ...

    def get_state(self, session_id: str) -> Awaitable[AttachedSessionState]: ...

    def bind(self, session_id: str) -> Awaitable[AttachedSessionState]: ...

    def deliver_wake(
        self,
        session_id: str,
        text: str,
        *,
        client_message_id: str | None = None,
    ) -> Awaitable[WakeReceipt]: ...

    def interrupt(self, session_id: str) -> Awaitable[bool | None]: ...

    def parse_transcript_rows(
        self,
        rows: Sequence[RawRow],
        cursor_state: object,
    ) -> tuple[object, tuple[AnyEntry, ...]]: ...


def _format_tool_call(entry: ToolCall, limit: int) -> str:
    if not entry.tool_input:
        return f"{entry.name}()"
    encoded = json.dumps(
        dict(entry.tool_input), separators=(",", ":"), sort_keys=True, ensure_ascii=False
    )
    return _truncate(f"{entry.name}({encoded})", limit)


def _reasoning_step(entry: Reasoning, limit: int) -> ProjectedWorkStep | None:
    text = entry.text.strip()
    if not text:
        return None
    end_iso = _utc_iso(entry.at)
    start_iso = _subtract_ms(end_iso, entry.duration_ms)
    return ProjectedWorkStep(
        item_id=entry.block or entry.key,
        kind="agent_reasoning",
        payload=_truncate(text, limit),
        created_at=start_iso or end_iso,
        started_at=start_iso or end_iso,
        ended_at=end_iso,
        activity_pending=False,
    )


def _tool_result_step(entry: ToolResult, limit: int) -> ProjectedWorkStep:
    pending = entry.status is ToolStatus.BACKGROUND
    end_iso = _utc_iso(entry.at)
    start_iso = _subtract_ms(end_iso, entry.duration_ms)
    content = entry.content.strip()
    payload = _truncate(content, limit) if content else f"[{entry.status.value}]"
    return ProjectedWorkStep(
        item_id=entry.key,
        kind="code_output",
        payload=payload,
        created_at=start_iso or end_iso,
        started_at=start_iso or end_iso,
        ended_at=None if pending else end_iso,
        activity_pending=pending,
    )


def _unanswered_call_ids(entries: Sequence[AnyEntry]) -> frozenset[str]:
    open_calls: set[str] = set()
    for entry in entries:
        if isinstance(entry, ToolCall):
            if not is_user_display_tool(entry.name):
                open_calls.add(entry.call_id)
        elif isinstance(entry, ToolResult):
            open_calls.discard(entry.call_id)
        elif isinstance(entry, (HumanInput, TurnEnd, Interrupt, Failure)):
            open_calls.clear()
    return frozenset(open_calls)


def entries_to_work_steps(
    entries: Sequence[AnyEntry],
    *,
    max_payload_chars: int = _DEFAULT_MAX_PAYLOAD_CHARS,
) -> list[ProjectedWorkStep]:
    steps: list[ProjectedWorkStep] = []
    skipped_calls: set[str] = set()
    unanswered_calls = _unanswered_call_ids(entries)
    for entry in entries:
        if isinstance(entry, Reasoning):
            step = _reasoning_step(entry, max_payload_chars)
            if step is not None:
                steps.append(step)
        elif isinstance(entry, ToolCall):
            if is_user_display_tool(entry.name):
                skipped_calls.add(entry.call_id)
                continue
            at_iso = _utc_iso(entry.at)
            steps.append(
                ProjectedWorkStep(
                    item_id=entry.key,
                    kind="agent_code",
                    payload=_format_tool_call(entry, max_payload_chars),
                    source=entry.name,
                    created_at=at_iso,
                    started_at=at_iso,
                    activity_pending=entry.call_id in unanswered_calls,
                )
            )
        elif isinstance(entry, ToolResult):
            if entry.call_id in skipped_calls:
                continue
            steps.append(_tool_result_step(entry, max_payload_chars))
        elif isinstance(entry, Failure) and entry.message.strip():
            at_iso = _utc_iso(entry.at)
            steps.append(
                ProjectedWorkStep(
                    item_id=entry.key,
                    kind="code_output",
                    payload=_truncate(entry.message.strip(), max_payload_chars),
                    created_at=at_iso,
                    started_at=at_iso,
                    ended_at=at_iso,
                    activity_pending=False,
                )
            )
    return steps
