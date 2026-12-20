from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from base.api_contracts.harness.arp.events import ToolResult, ToolUse
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_sequence

INVOKE_SUBAGENT = "invoke_subagent"
_CREATE_RESULT = "Created the following subagent"


@dataclass(frozen=True, slots=True)
class Child:
    conversation_id: str
    label: str | None


def parse_child(raw: object) -> Child | None:
    if not is_object_dict(raw):
        return None
    conversation_id = raw.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id:
        return None
    descriptor = raw.get("subagentDescriptor")
    named = descriptor if is_object_dict(descriptor) else {}
    label = next(
        (
            value
            for key in ("role", "typeName")
            if isinstance(value := named.get(key), str) and value
        ),
        None,
    )
    return Child(conversation_id=conversation_id, label=label)


def addressed_child(row: Mapping[str, object], call: Mapping[str, object] | None) -> str | None:
    if call is None or row.get("source") != "MODEL" or row.get("status") != "DONE":
        return None
    output = _without_stamps(row.get("content"))
    name = call.get("name")
    if name == INVOKE_SUBAGENT and output.startswith(_CREATE_RESULT + ":"):
        return _spawned_child(output.removeprefix(_CREATE_RESULT + ":").lstrip())
    args = call.get("args")
    recipient = args.get("Recipient") if is_object_dict(args) else None
    if (
        name == "send_message"
        and isinstance(recipient, str)
        and recipient
        and output == f'Message sent to "{recipient}".'
    ):
        return recipient
    return None


def _spawned_child(output: str) -> str | None:
    try:
        raw = object_sequence(json.JSONDecoder().raw_decode(output))[0]
    except ValueError:
        return None
    child = parse_child(raw)
    return child.conversation_id if child is not None else None


# meiva:note
# The parent's GENERIC row identifies the child itself. Parallel descriptors can share a
# spawnStepIndex, so pair each result with its own call using the parent planner row.
def parent_spawns(
    rows: Sequence[Mapping[str, object]], *, turn_id: str
) -> Iterator[tuple[ToolUse, ToolResult]]:
    planner: Mapping[str, object] | None = None
    for row in rows:
        kind = row.get("type")
        if kind == "PLANNER_RESPONSE":
            planner = row
            continue
        if kind != "GENERIC" or planner is None:
            continue
        call = _parent_call(planner, row)
        if call is None or call.get("name") != INVOKE_SUBAGENT:
            continue
        child_id = addressed_child(row, call)
        if child_id is None:
            continue
        args = call.get("args")
        yield (
            ToolUse(
                turn_id,
                child_id,
                INVOKE_SUBAGENT,
                dict(args) if is_object_dict(args) else {},
            ),
            ToolResult(
                turn_id, child_id, is_error=False, content=_without_stamps(row.get("content"))
            ),
        )


def _parent_call(
    planner: Mapping[str, object], result: Mapping[str, object]
) -> Mapping[str, object] | None:
    calls = planner.get("tool_calls")
    start, end = planner.get("step_index"), result.get("step_index")
    if type(start) is not int or type(end) is not int or not is_object_list(calls):
        return None
    offset = end - start - 1
    if not 0 <= offset < len(calls):
        return None
    call = calls[offset]
    return call if is_object_dict(call) else None


# meiva:note
# A tool's output row opens with the CLI's own `Created At:` / `Completed At:` stamps, which say when the
# call ran and nothing about what it did.
def _without_stamps(content: object) -> str:
    if not isinstance(content, str):
        return ""
    lines = content.splitlines()
    start = 0
    while start < len(lines) and lines[start].startswith(("Created At:", "Completed At:")):
        start += 1
    return "\n".join(lines[start:]).strip()
