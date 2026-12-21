"""Project Codex turns, items, reasoning deltas, media, timing, and live usage."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from base.api_contracts.external_bridge.wire import BridgeArp, BridgeProjection, BridgeUsage
from base.api_contracts.harness.arp.events import (
    ContextCompacted,
    HarnessCause,
    ToolResult,
    ToolUse,
    TurnOrigin,
    TurnStarted,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.json_values import is_object_list
from base.lm.harness.codex.desktop import (
    DesktopTurn,
    Frame,
    input_images,
    input_key,
    input_text,
    required_id,
)
from base.lm.harness.codex.frames import JsonObject, as_object, as_text
from base.lm.harness.codex.mapping import assistant_text, item_event, text_delta
from base.lm.harness.codex.turns import TurnRecord, settle
from base.lm.harness.session import SessionTotals
from base.lm.harness.session.transcript.projection import COMPACTION_MARKER
from base.lm.pricing.cache_writes import cache_write_tokens, default_write_ttl

from .codex_state import CodexEdit, NativeInput, TurnView
from .inline_media import pack_inline_refs

_MAX_TEXT = 128 * 1024
_TOOL_TYPES = frozenset(
    {
        "commandExecution",
        "fileChange",
        "mcpToolCall",
        "dynamicToolCall",
        "collabAgentToolCall",
        "webSearch",
        "imageView",
        "sleep",
    }
)
_IN_PROGRESS_STATUSES = frozenset({"inProgress"})


def _truncate(text: str) -> str:
    raw = text.encode()
    if len(raw) <= _MAX_TEXT:
        return text
    return raw[:_MAX_TEXT].decode(errors="ignore") + "\n[Provider record excerpt]"


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _ms_to_iso(value: int | None) -> str | None:
    if value is None or value < 0:
        return None
    return datetime.fromtimestamp(value / 1000.0, tz=UTC).isoformat()


def _parse_utc(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.utcoffset() is not None else None


def _non_negative_span(
    started_at: str | None, ended_at: str | None
) -> tuple[str | None, str | None]:
    start = _parse_utc(started_at)
    end = _parse_utc(ended_at)
    if start is not None and end is not None and end < start:
        return started_at, None
    return started_at, ended_at


def _clock_ms(clock: Callable[[], float] | None) -> int | None:
    if clock is None:
        return None
    now = clock()
    if not math.isfinite(now) or now <= 0:
        return None
    return round(now * 1000)


def _item_timestamps(
    item: JsonObject,
    params: JsonObject,
    *,
    phase: str,
    clock: Callable[[], float] | None,
) -> tuple[int | None, int | None]:
    started_ms = _as_int(item.get("startedAtMs"))
    if started_ms is None:
        started_ms = _as_int(params.get("startedAtMs"))
    completed_ms = _as_int(item.get("completedAtMs"))
    if completed_ms is None:
        completed_ms = _as_int(params.get("completedAtMs"))
    if phase == "started" and started_ms is None:
        started_ms = _clock_ms(clock)
    if phase == "completed" and completed_ms is None:
        completed_ms = _clock_ms(clock)
    duration_ms = _as_int(item.get("durationMs"))
    if (
        started_ms is None
        and completed_ms is not None
        and duration_ms is not None
        and duration_ms >= 0
    ):
        started_ms = completed_ms - duration_ms
    return started_ms, completed_ms


def _reasoning_text(item: JsonObject) -> str:
    for field_name in ("summary", "content"):
        raw = item.get(field_name)
        if is_object_list(raw):
            parts = [part.strip() for part in raw if isinstance(part, str) and part.strip()]
            if parts:
                return "\n\n".join(parts)
        elif isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _extra_tool_event(item: JsonObject, *, phase: str, turn_id: str) -> ToolUse | ToolResult | None:
    kind = as_text(item.get("type"))
    item_id = as_text(item.get("id")) or ""
    if kind == "imageView":
        if phase == "started":
            return ToolUse(
                turn_id=turn_id,
                tool_use_id=item_id,
                name="view_image",
                tool_input={"path": as_text(item.get("path")) or ""},
            )
        return ToolResult(turn_id=turn_id, tool_use_id=item_id, is_error=False, content="")
    if kind == "sleep":
        if phase == "started":
            return ToolUse(
                turn_id=turn_id,
                tool_use_id=item_id,
                name="sleep",
                tool_input={"durationMs": _as_int(item.get("durationMs"))},
            )
        return ToolResult(turn_id=turn_id, tool_use_id=item_id, is_error=False, content="")
    return None


def _tool_use_and_result(
    item: JsonObject, *, turn_id: str, phase: str
) -> tuple[ToolUse | None, ToolResult | None]:
    kind = as_text(item.get("type"))
    if kind not in _TOOL_TYPES:
        return None, None
    params: dict[str, object] = {"item": item}
    started = item_event(params, phase="started", turn_id=turn_id)
    use = next((ev for ev in started if isinstance(ev, ToolUse)), None)
    if use is None:
        extra_use = _extra_tool_event(item, phase="started", turn_id=turn_id)
        use = extra_use if isinstance(extra_use, ToolUse) else None
    result: ToolResult | None = None
    if phase != "started" and item.get("status") not in _IN_PROGRESS_STATUSES:
        completed = item_event(params, phase="completed", turn_id=turn_id)
        result = next((ev for ev in completed if isinstance(ev, ToolResult)), None)
        if result is None:
            extra_result = _extra_tool_event(item, phase="completed", turn_id=turn_id)
            result = extra_result if isinstance(extra_result, ToolResult) else None
    return use, result


def _upsert_projection(
    edit: CodexEdit, turn: str, view: TurnView, item_key: str, timeline: TimelineItem
) -> None:
    prior = view.items.get(item_key)
    if prior is not None:
        if prior.item.source == "bridge" and timeline.source == "native":
            # A history response can omit a key that the same stable item already echoed live.
            timeline = timeline.model_copy(update={"source": "bridge"})
        started_at, ended_at = _non_negative_span(
            prior.item.started_at or timeline.started_at,
            timeline.ended_at or prior.item.ended_at,
        )
        if started_at != timeline.started_at or ended_at != timeline.ended_at:
            timeline = timeline.model_copy(update={"started_at": started_at, "ended_at": ended_at})
        if prior.item == timeline:
            return
        position = prior.position
    else:
        started_at, ended_at = _non_negative_span(timeline.started_at, timeline.ended_at)
        if started_at != timeline.started_at or ended_at != timeline.ended_at:
            timeline = timeline.model_copy(update={"started_at": started_at, "ended_at": ended_at})
        position = edit.point.offset + 1
        edit.point = replace(edit.point, offset=position)
    projection = BridgeProjection(
        provider_turn_id=turn, provider_item_id=item_key, position=position, item=timeline
    )
    view.items[item_key] = projection
    edit.payloads.append(projection)


def _start(
    edit: CodexEdit, turn_id: str, view: TurnView, item: JsonObject, native: NativeInput | None
) -> None:
    if view.origin is not None:
        return
    opening = native if native is not None and native.expected is None else None
    if opening is not None:
        view.origin = "bridge"
    else:
        view.origin = (
            "native" if item.get("type") == "userMessage" and native is None else "unknown"
        )
    edit.payloads.append(
        BridgeArp(
            event=TurnStarted(
                turn_id=turn_id,
                origin=TurnOrigin.INPUT if opening is not None else TurnOrigin.HARNESS,
                keys=(opening.operation,) if opening is not None else (),
                generation=edit.generation,
                cause=None if opening is not None else HarnessCause.UNKNOWN,
                detail=view.origin,
                provider_turn_id=turn_id,
            )
        )
    )


def _input(edit: CodexEdit, turn_id: str, item: JsonObject) -> NativeInput | None:
    key = input_key(item)
    native = edit.for_key(key) if key is not None else None
    if native is None or native.rejected:
        return None
    if native.expected not in (None, turn_id) or native.admitted not in (None, turn_id):
        return None
    return native


def _project_user_or_assistant(
    edit: CodexEdit,
    turn: str,
    view: TurnView,
    item: JsonObject,
    *,
    started_ms: int | None,
    completed_ms: int | None,
) -> bool:
    item_type = item.get("type")
    if item_type == "userMessage":
        native = _input(edit, turn, item)
        _start(edit, turn, view, item, native)
        item_id = required_id(item.get("id"))
        if native is not None:
            edit.in_context(native, turn, item_id)
        payload = _truncate(input_text(item))
        images, dims = pack_inline_refs(input_images(item), text_bytes=len(payload.encode()))
        timeline = TimelineItem(
            item_id=f"{turn}:{item_id}",
            kind="user_message",
            source="bridge" if native is not None else "native",
            payload=payload,
            created_at=_ms_to_iso(started_ms if started_ms is not None else completed_ms),
            images=images,
            image_dimensions=dims,
        )
        _upsert_projection(edit, turn, view, item_id, timeline)
        return True
    if (reply := assistant_text(item)) is not None:
        _start(edit, turn, view, item, None)
        item_id = required_id(item.get("id"))
        timeline = TimelineItem(
            item_id=f"{turn}:{item_id}",
            kind="assistant_message",
            payload=_truncate(reply),
            created_at=_ms_to_iso(completed_ms if completed_ms is not None else started_ms),
            reply_mode="bridge",
        )
        _upsert_projection(edit, turn, view, item_id, timeline)
        return True
    return False


def _project_reasoning(
    edit: CodexEdit,
    turn: str,
    view: TurnView,
    item: JsonObject,
    *,
    phase: str,
    started_ms: int | None,
    completed_ms: int | None,
) -> None:
    item_id = required_id(item.get("id"))
    prior = view.items.get(item_id)
    text = _reasoning_text(item)
    if phase != "started" and not text and prior is None:
        return
    _start(edit, turn, view, item, None)
    start_iso = _ms_to_iso(started_ms)
    end_iso = _ms_to_iso(completed_ms) if phase != "started" else None
    if phase == "started":
        payload = prior.item.payload if prior is not None else ""
    else:
        payload = _truncate(text or (prior.item.payload if prior is not None else ""))
    timeline = TimelineItem(
        item_id=f"{turn}:{item_id}",
        kind="reasoning",
        payload=payload,
        created_at=end_iso or start_iso,
        started_at=start_iso,
        ended_at=end_iso,
        activity_pending=True if phase == "started" else None,
    )
    _upsert_projection(edit, turn, view, item_id, timeline)


def _project_compaction(
    edit: CodexEdit,
    turn: str,
    view: TurnView,
    item: JsonObject,
    *,
    phase: str,
    at_iso: str | None,
) -> None:
    if phase == "started":
        return
    item_id = required_id(item.get("id"))
    _start(edit, turn, view, item, None)
    _upsert_projection(
        edit,
        turn,
        view,
        item_id,
        TimelineItem(
            item_id=f"{turn}:{item_id}",
            kind="system_note",
            note_type="compact_summary",
            note_harness="codex",
            source="contextCompaction",
            payload=COMPACTION_MARKER,
            created_at=at_iso,
        ),
    )


def _project_tool_call(
    edit: CodexEdit,
    turn: str,
    view: TurnView,
    item_id: str,
    use: ToolUse,
    *,
    phase: str,
    start_iso: str | None,
    end_iso: str | None,
) -> None:
    call_payload = json.dumps(use.tool_input, ensure_ascii=False) if use.tool_input else use.name
    call_key = f"{item_id}:call"
    _upsert_projection(
        edit,
        turn,
        view,
        call_key,
        TimelineItem(
            item_id=f"{turn}:{call_key}",
            kind="tool_call",
            source=use.name,
            payload=_truncate(call_payload),
            created_at=start_iso or end_iso,
            started_at=start_iso,
            ended_at=None,
            activity_pending=True if phase == "started" else None,
        ),
    )


def _project_tool_output(
    edit: CodexEdit,
    turn: str,
    view: TurnView,
    item_id: str,
    result: ToolResult,
    *,
    start_iso: str | None,
    end_iso: str | None,
) -> None:
    out_key = f"{item_id}:output"
    call_prior = view.items.get(f"{item_id}:call")
    inherited_start = (
        start_iso or (call_prior.item.started_at if call_prior is not None else None) or end_iso
    )
    out_payload = result.content or ("Tool failed" if result.is_error else "")
    _upsert_projection(
        edit,
        turn,
        view,
        out_key,
        TimelineItem(
            item_id=f"{turn}:{out_key}",
            kind="tool_call_output",
            payload=_truncate(out_payload),
            created_at=end_iso or inherited_start,
            started_at=inherited_start,
            ended_at=end_iso,
        ),
    )


def _project_tool_or_compaction(
    edit: CodexEdit,
    turn: str,
    view: TurnView,
    item: JsonObject,
    *,
    phase: str,
    started_ms: int | None,
    completed_ms: int | None,
) -> None:
    start_iso = _ms_to_iso(started_ms)
    end_iso = _ms_to_iso(completed_ms) if phase != "started" else None
    if as_text(item.get("type")) == "contextCompaction":
        _project_compaction(edit, turn, view, item, phase=phase, at_iso=end_iso or start_iso)
        return
    use, result = _tool_use_and_result(item, turn_id=turn, phase=phase)
    if use is None and result is None:
        return
    item_id = required_id(item.get("id"))
    _start(edit, turn, view, item, None)
    if use is not None:
        _project_tool_call(
            edit, turn, view, item_id, use, phase=phase, start_iso=start_iso, end_iso=end_iso
        )
    if result is not None:
        _project_tool_output(
            edit, turn, view, item_id, result, start_iso=start_iso, end_iso=end_iso
        )


def _put_item(
    edit: CodexEdit,
    turn: str,
    view: TurnView,
    item: JsonObject,
    *,
    phase: str,
    params: JsonObject,
    clock: Callable[[], float] | None,
) -> None:
    started_ms, completed_ms = _item_timestamps(item, params, phase=phase, clock=clock)
    item_type = as_text(item.get("type"))
    if item_type in {"userMessage", "agentMessage"}:
        # Hold userMessage until completed/history so PENDING never clears on item/started.
        if phase == "started":
            return
        _ = _project_user_or_assistant(
            edit, turn, view, item, started_ms=started_ms, completed_ms=completed_ms
        )
        return
    if item_type == "reasoning":
        _project_reasoning(
            edit, turn, view, item, phase=phase, started_ms=started_ms, completed_ms=completed_ms
        )
        return
    _project_tool_or_compaction(
        edit, turn, view, item, phase=phase, started_ms=started_ms, completed_ms=completed_ms
    )


def _project_reasoning_delta(
    edit: CodexEdit, turn_id: str, view: TurnView, params: JsonObject
) -> None:
    item_id = as_text(params.get("itemId"))
    delta = as_text(params.get("delta"))
    if not item_id or not delta:
        return
    prior = view.items.get(item_id)
    if prior is None or prior.item.kind != "reasoning" or prior.item.activity_pending is not True:
        return
    _start(edit, turn_id, view, {}, None)
    updated = prior.item.model_copy(update={"payload": _truncate(prior.item.payload + delta)})
    _upsert_projection(edit, turn_id, view, item_id, updated)


def project_turn(edit: CodexEdit, turn: DesktopTurn, *, thread_id: str) -> None:
    view = edit.turn(turn.id)
    for item in turn.items:
        item_phase = "started" if item.get("status") in _IN_PROGRESS_STATUSES else "history"
        _put_item(edit, turn.id, view, item, phase=item_phase, params={}, clock=None)
    if not view.completed and turn.status != "inProgress":
        _start(edit, turn.id, view, {}, None)
        record = TurnRecord(
            parts=tuple(
                projection.item.payload
                for projection in view.items.values()
                if projection.item.kind == "assistant_message"
            )
        )
        result = settle(
            turn_id=turn.id,
            session_id=thread_id,
            turn=turn.model_dump(by_alias=True),
            record=record,
            totals=SessionTotals(),
        )
        edit.payloads.append(BridgeArp(event=replace(result.completed, generation=edit.generation)))
        view.completed = True
    edit.put_turn(turn.id, view)


def _usage_total_signature(total: JsonObject) -> tuple[int, int, int, int, int]:
    return (
        _as_int(total.get("inputTokens")) or 0,
        _as_int(total.get("outputTokens")) or 0,
        _as_int(total.get("cachedInputTokens")) or 0,
        _as_int(total.get("cacheWriteInputTokens")) or 0,
        _as_int(total.get("reasoningOutputTokens")) or 0,
    )


def _usage_occurred_at(clock: Callable[[], float] | None) -> str:
    ms = _clock_ms(clock)
    epoch = ms / 1000.0 if ms is not None else 0.0
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def _build_live_usage(
    *,
    call_id: str,
    last: JsonObject,
    model: str | None,
    clock: Callable[[], float] | None,
) -> BridgeUsage:
    raw_cache_read = _as_int(last.get("cachedInputTokens"))
    cache_read = raw_cache_read if raw_cache_read is not None and raw_cache_read >= 0 else None
    cache_write = max(0, _as_int(last.get("cacheWriteInputTokens")) or 0)
    w5m, w1h, w30m = cache_write_tokens(
        {"cache_creation": cache_write}, default_ttl=default_write_ttl(model)
    )
    return BridgeUsage(
        call_id=call_id,
        occurred_at=_usage_occurred_at(clock),
        model=model,
        input_tokens=max(0, _as_int(last.get("inputTokens")) or 0),
        output_tokens=max(0, _as_int(last.get("outputTokens")) or 0),
        cache_read_tokens=cache_read,
        cache_write_5m=w5m,
        cache_write_1h=w1h,
        cache_write_30m=w30m,
        reasoning_tokens=max(0, _as_int(last.get("reasoningOutputTokens")) or 0),
        has_tokens=True,
    )


def project_token_usage(
    edit: CodexEdit,
    params: JsonObject,
    *,
    thread_id: str,
    model: str | None,
    clock: Callable[[], float] | None,
) -> None:
    turn_id = as_text(params.get("turnId"))
    if not turn_id:
        return
    token_usage = as_object(params.get("tokenUsage"))
    last = as_object(token_usage.get("last"))
    tokens_in = _as_int(last.get("inputTokens")) or 0
    tokens_out = _as_int(last.get("outputTokens")) or 0
    if not last or (tokens_in <= 0 and tokens_out <= 0):
        return
    total = as_object(token_usage.get("total"))
    total_sig = _usage_total_signature(total) if total else None
    view = edit.turn(turn_id)
    if total_sig is not None and view.last_usage_total == total_sig:
        return
    view.usage_steps += 1
    if total_sig is not None:
        view.last_usage_total = total_sig
    edit.put_turn(turn_id, view)
    edit.payloads.append(
        _build_live_usage(
            call_id=f"codex:{thread_id}:{turn_id}:step:{view.usage_steps}",
            last=last,
            model=model,
            clock=clock,
        )
    )


def project_frame(
    edit: CodexEdit,
    frame: Frame,
    *,
    thread_id: str,
    clock: Callable[[], float] | None = None,
) -> None:
    method, params = frame
    if method in {"turn/started", "turn/completed"}:
        raw = as_object(params.get("turn"))
        project_turn(edit, DesktopTurn.model_validate(raw), thread_id=thread_id)
        return
    if method in {
        "thread/status/changed",
        "thread/settings/updated",
        "model/rerouted",
        "thread/tokenUsage/updated",
    }:
        return
    turn_id = required_id(params.get("turnId"))
    view = edit.turn(turn_id)
    if method in {"item/reasoning/summaryTextDelta", "item/reasoning/textDelta"}:
        _project_reasoning_delta(edit, turn_id, view, params)
        edit.put_turn(turn_id, view)
        return
    item = as_object(params.get("item"))
    if method in {"item/started", "item/completed"}:
        phase = "started" if method == "item/started" else "completed"
        _put_item(edit, turn_id, view, item, phase=phase, params=params, clock=clock)
    if not view.completed:
        _live_events(edit, method, params, view, turn_id)
    edit.put_turn(turn_id, view)


def _live_events(
    edit: CodexEdit, method: str, params: JsonObject, view: TurnView, turn_id: str
) -> None:
    if method == "item/agentMessage/delta":
        _start(edit, turn_id, view, {}, None)
        events = text_delta(params, turn_id)
    else:
        phase = "started" if method == "item/started" else "completed"
        events = [
            ev
            for ev in item_event(params, phase=phase, turn_id=turn_id)
            if not isinstance(ev, ContextCompacted) or phase == "completed"
        ]
        if events:
            _start(edit, turn_id, view, {}, None)
    edit.payloads.extend(BridgeArp(event=event) for event in events)
