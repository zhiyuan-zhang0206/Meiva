from __future__ import annotations

import shlex
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

from base.api_contracts.harness.arp.events import HarnessCause, Usage
from base.host.boundary.json_values import is_object_dict, is_object_list
from meiva_meta_harness.harness.codex.transcript.clock import iso_at, parse_iso_ms
from meiva_meta_harness.harness.codex.transcript.errors import MissingFieldError, UnknownValueError
from meiva_meta_harness.harness.codex.transcript.items import (
    Where,
    as_anomaly,
    failure_entry,
    interrupt_entry,
    item_entries,
    remember_inputs,
    turn_end_entry,
)
from meiva_meta_harness.harness.codex.transcript.notice_links import NoticeLinks
from meiva_meta_harness.harness.codex.transcript.scalars import opt_int, opt_text, req_int, text
from meiva_meta_harness.harness.codex.transcript.shapes import (
    Obj,
    obj,
    objects,
    opt_objects,
    opt_strings,
    strings,
)
from meiva_meta_harness.harness.session.transcript.entries import (
    AnyEntry,
    Notice,
    Order,
    TokenUsage,
)

# meiva:note
# The rollout read as a supplement to the protocol history, for what the history lacks: per-sample
# token usage (`token_usage_record`), the turn's own end (`task_complete`, `turn_aborted`) and the
# sub-agent report a finished child leaves in its parent (`<subagent_notification>`). Content the
# history also carries is read too, so a rollout alone is enough, and the double write is resolved by
# key: an `event_msg/item_completed` and the `response_item` of the same assistant message or reasoning
# share the item id and so the key, and the projection keeps the first. Three rows are deliberately not
# read: a user `response_item` (its twin in `item_completed` is the only one carrying the client id, and
# its own id differs), the tool-call and output `response_item`s (a command is structured only in
# `item_completed`; the call is the orchestrator's JavaScript) and the `<turn_aborted>` message (the
# `turn_aborted` event says the same).
# meiva:link meiva_meta_harness/harness/docs/transcript-projection.md

_QUIET_LINES = frozenset(
    {
        "session_meta",
        "turn_context",
        "world_state",
        "compacted",
        "inter_agent_communication_metadata",
    }
)
_QUIET_EVENTS = frozenset({"task_started", "token_count", "thread_settings_applied"})
_QUIET_RESPONSES = frozenset(
    {
        "reasoning",
        "agent_message",
        "configuration_update",
        "additional_tools",
        "custom_tool_call",
        "custom_tool_call_output",
        "function_call",
        "function_call_output",
    }
)
_NOTIFICATION = "<subagent_notification>"
_NOTIFICATION_END = "</subagent_notification>"


def parse_rollout(
    lines: Iterable[object], *, record: str, input_turns: Collection[str] = ()
) -> list[AnyEntry]:
    return RolloutReader(record, input_turns).entries(lines)


class RolloutReader:
    def __init__(self, record: str, input_turns: Collection[str] = ()) -> None:
        self._record = record
        self._opened = set(input_turns)
        self._links = NoticeLinks()

    def entries(self, lines: Iterable[object]) -> list[AnyEntry]:
        return self._links.entries(self._read(line) for line in lines)

    def seed_spawns(self, lines: Iterable[object]) -> None:
        self._links.seed_spawns(parse_rollout_line(line, record=self._record) for line in lines)

    def _read(self, line: object) -> list[AnyEntry]:
        read = parse_rollout_line(line, record=self._record, input_turns=self._opened)
        remember_inputs(read, self._opened)
        return read


def parse_rollout_line(
    line: object, *, record: str, input_turns: Collection[str] = ()
) -> list[AnyEntry]:
    row: Obj = line if is_object_dict(line) else {}
    subject = f"line{opt_int(row, 'ordinal')}"
    try:
        kind = text(row, "type")
        if kind in _QUIET_LINES:
            return []
        reader = _reader(kind)
        at = Stamp(parse_iso_ms(text(row, "timestamp"), "timestamp"), req_int(row, "ordinal"))
        return reader(obj(row.get("payload"), "payload"), at, record, input_turns)
    except (MissingFieldError, UnknownValueError) as error:
        order = Order(opt_int(row, "ordinal") or 0, 0)
        return [as_anomaly(error, subject=subject, order=order, record=record, turn=None)]


def _reader(kind: str) -> LineReader:
    reader = _LINES.get(kind)
    if reader is None:
        raise UnknownValueError(kind)
    return reader


@dataclass(frozen=True, slots=True)
class Stamp:
    ms: int
    seq: int


type LineReader = Callable[[Obj, Stamp, str, Collection[str]], list[AnyEntry]]


def _event(payload: Obj, at: Stamp, record: str, input_turns: Collection[str]) -> list[AnyEntry]:
    kind = text(payload, "type")
    if kind in _QUIET_EVENTS:
        return []
    if kind == "item_completed":
        return _item_completed(payload, at, record, input_turns)
    if kind == "task_complete":
        return [_turn_end(payload, at, record)]
    if kind == "turn_aborted":
        return [interrupt_entry(opt_text(payload, "turn_id"), at.ms, at.seq, record)]
    raise UnknownValueError(f"event_msg/{kind}")


# meiva:note
# A turn's own end. A turn that failed says so on this row and on no other: `error` holds the CLI's `message` and its
# `codex_error_info` (a word such as `unauthorized`, or an object). An abort may name no turn (`"turn_id": null` was seen
# in real rollouts); it is an interrupt of the turn that is open.
def _turn_end(payload: Obj, at: Stamp, record: str) -> AnyEntry:
    turn = text(payload, "turn_id")
    error = payload.get("error")
    if not is_object_dict(error):
        return turn_end_entry(turn, at.ms, at.seq, record)
    info = error.get("codex_error_info")
    said = (opt_text(error, "message") or "").strip() or (info if isinstance(info, str) else "")
    return failure_entry(turn, said or "the turn failed", at.ms, at.seq, record)


def _item_completed(
    payload: Obj, at: Stamp, record: str, input_turns: Collection[str]
) -> list[AnyEntry]:
    item = obj(payload.get("item"), "item")
    if item.get("type") == "SubAgentActivity":
        return []
    where = Where(
        turn=text(payload, "turn_id"),
        record=record,
        started_ms=req_int(payload, "started_at_ms"),
        completed_ms=opt_int(payload, "completed_at_ms"),
        seq=at.seq,
    )
    return item_entries(_as_history_item(item), where, input_turns)


def _response(
    payload: Obj, at: Stamp, record: str, _input_turns: Collection[str]
) -> list[AnyEntry]:
    kind = text(payload, "type")
    if kind in _QUIET_RESPONSES:
        return []
    if kind == "message":
        return _message(payload, at, record)
    raise UnknownValueError(f"response_item/{kind}")


def _message(payload: Obj, at: Stamp, record: str) -> list[AnyEntry]:
    if text(payload, "role") != "user" or not _is_subagent_notification(payload):
        return []
    body = "".join(text(part, "text") for part in opt_objects(payload, "content") if "text" in part)
    body = body.strip()
    if not body.startswith(_NOTIFICATION) or not body.endswith(_NOTIFICATION_END):
        return []
    return [
        Notice(
            key=f"notice:{text(payload, 'id')}",
            order=Order(at.seq, 0),
            record=record,
            at=iso_at(at.ms),
            text=body.removeprefix(_NOTIFICATION).removesuffix(_NOTIFICATION_END).strip(),
            cause=HarnessCause.BACKGROUND_TASK,
            opens_turn=False,
        )
    ]


def user_response_mirrors(
    response: Mapping[str, object], submitted: Mapping[str, object], turn_id: str
) -> bool:
    if response.get("turn_id", turn_id) != turn_id:
        return False
    metadata = response.get("internal_chat_message_metadata_passthrough")
    if is_object_dict(metadata) and metadata.get("turn_id", turn_id) != turn_id:
        return False
    if response.get("client_id", submitted.get("client_id")) != submitted.get("client_id"):
        return False
    raw = _user_content(response.get("content"), text_kind="input_text", image_kind="input_image")
    native = _user_content(submitted.get("content"), text_kind="text", image_kind="image")
    return raw is not None and raw == native


def _user_content(
    content: object, *, text_kind: str, image_kind: str
) -> list[tuple[str, str]] | None:
    if not is_object_list(content):
        return None
    blocks: list[tuple[str, str]] = []
    for part in content:
        if not is_object_dict(part):
            return None
        match part.get("type"):
            case kind if kind == text_kind and isinstance(value := part.get("text"), str):
                blocks.append(("text", value))
            case kind if kind == image_kind and isinstance(value := part.get("image_url"), str):
                blocks.append(("image", value))
            case _:
                return None
    return blocks


def _is_subagent_notification(payload: Obj) -> bool:
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    if not is_object_dict(metadata) or opt_strings(metadata, "content_item_kinds") != [
        "multi_agent.subagent_notification"
    ]:
        return False
    items = opt_objects(metadata, "content_item_metadata")
    if len(items) != 1:
        return False
    provenance = items[0].get("provenance")
    return (
        is_object_dict(provenance)
        and provenance.get("type") == "tool"
        and provenance.get("namespace") == "multi_agent_v1"
    )


def _usage(payload: Obj, at: Stamp, record: str, _input_turns: Collection[str]) -> list[AnyEntry]:
    sample = obj(payload.get("usage"), "usage")
    response = text(payload, "response_id")
    return [
        TokenUsage(
            key=f"usage:{response}",
            order=Order(at.seq, 0),
            record=record,
            turn=text(payload, "turn_id"),
            at=iso_at(at.ms),
            message_ref=response,
            usage=Usage(
                input_tokens=req_int(sample, "input_tokens"),
                output_tokens=req_int(sample, "output_tokens"),
                cache_creation_input_tokens=opt_int(sample, "cache_write_input_tokens") or 0,
                cache_read_input_tokens=opt_int(sample, "cached_input_tokens") or 0,
            ),
        )
    ]


_LINES: dict[str, LineReader] = {
    "event_msg": _event,
    "response_item": _response,
    "token_usage_record": _usage,
}


# meiva:note
# The rollout spells an item in its own Rust-serde shape; this returns the protocol's. The command is
# the argv joined the way a shell would read it back, so the text differs from the history's only in
# quoting.
def _as_history_item(item: Obj) -> Obj:
    kind = text(item, "type")
    convert = _CONVERT.get(kind)
    if convert is None:
        raise UnknownValueError(f"item_completed/{kind}")
    return convert(item)


def _user_item(item: Obj) -> Obj:
    content: list[Obj] = []
    for part in objects(item, "content"):
        if opt_text(part, "type") == "image":
            content.append({"type": "image", "url": part.get("image_url")})
        else:
            content.append(part)
    return {
        "type": "userMessage",
        "id": text(item, "id"),
        "clientId": item.get("client_id"),
        "content": content,
    }


def _agent_item(item: Obj) -> Obj:
    body = "".join(text(part, "text") for part in objects(item, "content"))
    return {
        "type": "agentMessage",
        "id": text(item, "id"),
        "text": body,
        "phase": item.get("phase"),
    }


def _reasoning_item(item: Obj) -> Obj:
    return {
        "type": "reasoning",
        "id": text(item, "id"),
        "summary": item.get("summary_text"),
        "content": item.get("raw_content"),
    }


def _compaction_item(item: Obj) -> Obj:
    return {"type": "contextCompaction", "id": text(item, "id")}


def _command_item(item: Obj) -> Obj:
    spent = obj(item.get("duration"), "duration")
    return {
        "type": "commandExecution",
        "id": text(item, "id"),
        "command": shlex.join(strings(item, "command")),
        "cwd": unquote(urlparse(text(item, "cwd")).path),
        "status": text(item, "status"),
        "aggregatedOutput": item.get("aggregated_output"),
        "exitCode": item.get("exit_code"),
        "durationMs": req_int(spent, "secs") * 1000 + req_int(spent, "nanos") // 1_000_000,
    }


def _collab_item(item: Obj) -> Obj:
    agents: list[Obj] = [
        {"threadId": agent.get("thread_id"), "agentNickname": agent.get("agent_nickname")}
        for agent in opt_objects(item, "receiver_agents")
    ]
    words = text(item, "tool").split("_")
    return {
        "type": "collabAgentToolCall",
        "id": text(item, "id"),
        "tool": words[0] + "".join(word.capitalize() for word in words[1:]),
        "status": text(item, "status"),
        "receiverThreadIds": item.get("receiver_thread_ids"),
        "receiverAgents": agents,
        "prompt": item.get("prompt"),
        "model": item.get("model"),
    }


# meiva:note
# The rollout's file change is a map from path to `{type, content | unified_diff}`; the protocol's is a list of
# `{path, kind, diff}`. A picture is never copied: the image view names the file only.
def _file_change_item(item: Obj) -> Obj:
    changes: list[Obj] = []
    raw = item.get("changes")
    for path, change in (raw if is_object_dict(raw) else {}).items():
        if not is_object_dict(change):
            continue
        diff = change.get("unified_diff") or change.get("content")
        changes.append(
            {
                "path": path,
                "kind": change.get("type"),
                "diff": diff if isinstance(diff, str) else None,
            }
        )
    return {
        "type": "fileChange",
        "id": text(item, "id"),
        "changes": changes,
        "status": text(item, "status"),
        "output": item.get("stdout"),
    }


def _image_view_item(item: Obj) -> Obj:
    return {
        "type": "imageView",
        "id": text(item, "id"),
        "path": unquote(urlparse(text(item, "path")).path),
    }


def _extension_item(item: Obj) -> Obj:
    kind = text(item, "kind")
    if kind == "clock.sleep":
        return {"type": "sleep", "id": text(item, "id"), "durationMs": item.get("durationMs")}
    if kind != "web.search":
        raise UnknownValueError(f"item_completed/Extension:{kind}")
    return {
        "type": "webSearch",
        "id": text(item, "id"),
        "query": text(item, "query"),
        "results": item.get("results"),
    }


def _mcp_item(item: Obj) -> Obj:
    return {
        "type": "mcpToolCall",
        "id": text(item, "id"),
        "server": item.get("server"),
        "tool": item.get("tool"),
        "arguments": item.get("arguments"),
        "result": item.get("result"),
        "status": item.get("status"),
    }


_CONVERT: dict[str, Callable[[Obj], Obj]] = {
    "McpToolCall": _mcp_item,
    "FileChange": _file_change_item,
    "ImageView": _image_view_item,
    "Extension": _extension_item,
    "UserMessage": _user_item,
    "AgentMessage": _agent_item,
    "Reasoning": _reasoning_item,
    "ContextCompaction": _compaction_item,
    "CommandExecution": _command_item,
    "CollabAgentToolCall": _collab_item,
}
