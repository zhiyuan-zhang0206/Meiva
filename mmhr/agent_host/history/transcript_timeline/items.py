from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, TypeGuard

from base.api_contracts.conversation.chat.user_delivery import UserDeliveryMode
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime.events import SdkCall
from base.lm.harness.session.transcript.drafts import DraftKind, TimelineDraft
from base.lm.harness.session.transcript.entries import ToolStatus

# meiva:note
# What one timeline draft of a harness record becomes as a `TimelineItem`: raw `assistant_message`
# payloads are preserved verbatim alongside objective wake/delivery provenance so read-time
# classifiers evaluate display visibility without mutating stored text. No item id is decided here:
# the caller numbers the items.
# meiva:link base/lm/harness/docs/transcript-projection.md


def _delivery_mode(value: str | None) -> Literal["naive", "prefix"] | None:
    if value is None:
        return None
    mode = UserDeliveryMode(value)
    return "naive" if mode is UserDeliveryMode.NAIVE else "prefix"


@dataclass(frozen=True, slots=True)
class ReplyPolicy:
    explicit_visibility: bool
    delivery_mode: str | None


def item_of(
    draft: TimelineDraft,
    sent_items: Mapping[str, TimelineItem],
    *,
    non_human: bool,
    policy: ReplyPolicy,
    render_tool: Callable[[str, Mapping[str, object]], str],
) -> TimelineItem:
    match draft.kind:
        case DraftKind.USER_MESSAGE:
            return _inbound(draft, sent_items)
        case DraftKind.ASSISTANT_MESSAGE:
            return _base(
                draft,
                "assistant_message",
                draft.payload,
                reply_mode=_delivery_mode(policy.delivery_mode),
                non_human_wake=non_human,
                explicit_visibility=policy.explicit_visibility,
            )
        case DraftKind.REASONING:
            return _base(draft, "reasoning", draft.payload, measured_duration_ms=draft.reasoning_ms)
        case DraftKind.TOOL_CALL:
            name = draft.tool_name or ""
            return _base(
                draft,
                "tool_call",
                render_tool(name, draft.tool_input or {}),
                source=name if name != "execute_code" else None,
                sdk_calls=[SdkCall(method=name, count=1)],
            )
        case DraftKind.TOOL_CALL_OUTPUT:
            return _base(
                draft,
                "tool_call_output",
                draft.payload,
                tool_is_error=_tool_failed(draft.tool_status),
            )
        case DraftKind.SYSTEM_NOTE:
            return _base(draft, "system_note", _marker_line(draft), source=draft.source)


def _tool_failed(status: ToolStatus | None) -> bool | None:
    match status:
        case None | ToolStatus.BACKGROUND:
            return None
        case ToolStatus.OK:
            return False
        case ToolStatus.ERROR | ToolStatus.DENIED | ToolStatus.ABORTED:
            return True


# meiva:note
# A page shows a marker that is not a tagged note only as a `status:` or an `error:` line and flags any other payload
# as one it does not recognise. The markers the projection writes itself (an interrupt, a compaction, a failure) are
# such lines already; a notice the CLI filed (a finished background task, a timer, a sub-agent's start) carries its
# cause as the source, which is no note tag, and its own words as the payload, so it is made a status line here.
def _marker_line(draft: TimelineDraft) -> str:
    if draft.source is None or draft.payload.startswith(("status:", "error:")):
        return draft.payload
    return f"status:{draft.payload}"


def _inbound(draft: TimelineDraft, sent_items: Mapping[str, TimelineItem]) -> TimelineItem:
    prebuilt = sent_items.get(draft.part_ref) if draft.part_ref else None
    if prebuilt is not None:
        return prebuilt
    return _base(draft, "user_message", draft.payload, source=draft.source)


def _base(draft: TimelineDraft, kind: str, payload: str, **fields: object) -> TimelineItem:
    return TimelineItem.model_validate(
        {
            **fields,
            "item_id": "pending",
            "kind": kind,
            "payload": payload,
            "created_at": draft.at,
        }
    )


def _first_str(mapping: Mapping[str, object], *keys: str) -> str | None:
    return next((val for k in keys if isinstance(val := mapping.get(k), str) and val), None)


def _format_write_tool_use(tool_input: Mapping[str, object]) -> str:
    path = _first_str(tool_input, "file_path", "Path", "TargetFile")
    content = _first_str(tool_input, "content", "Content", "CodeContent")
    return f"# {path}\n{content.rstrip()}" if path and content is not None else ""


def _format_edit_tool_use(tool_input: Mapping[str, object]) -> str:
    path = _first_str(tool_input, "file_path", "Path", "TargetFile")
    old = _first_str(tool_input, "old_string", "Target", "TargetContent")
    new = _first_str(tool_input, "new_string", "Replacement", "ReplacementContent")
    if path and old is not None and isinstance(new, str):
        return f"# {path}\n--- old\n{old.rstrip()}\n+++ new\n{new.rstrip()}"
    return ""


def format_tool_use(name: str, tool_input: Mapping[str, object]) -> str:
    if (
        name in {"Bash", "command", "run_command"}
        and (cmd := _first_str(tool_input, "command", "CommandLine"))
        and cmd.strip()
    ):
        return cmd
    if name == "patch" and (rendered := _format_patch_tool_use(tool_input)):
        return rendered
    if name in {"Write", "write_file", "write_to_file"} and (
        r := _format_write_tool_use(tool_input)
    ):
        return r
    if name in {"Edit", "edit_file", "replace_file_content"} and (
        r := _format_edit_tool_use(tool_input)
    ):
        return r
    return json.dumps(dict(tool_input), ensure_ascii=False, indent=2) if tool_input else name


def _is_object_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, Mapping)


def is_object_sequence(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, Sequence) and not isinstance(value, str | bytes)


def _format_patch_change(raw_entry: object) -> str | None:
    if not _is_object_mapping(raw_entry):
        return None
    entry: dict[str, object] = {str(k): v for k, v in raw_entry.items()}
    if not (path := _first_str(entry, "path")):
        return None
    header = f"# {kind}: {path}" if (kind := _first_str(entry, "kind")) else f"# {path}"
    diff = entry.get("diff")
    return f"{header}\n{diff.rstrip()}" if isinstance(diff, str) and diff.strip() else header


def _format_patch_tool_use(tool_input: Mapping[str, object]) -> str:
    changes = tool_input.get("changes")
    if is_object_sequence(changes) and changes:
        blocks = [r for raw in changes if (r := _format_patch_change(raw)) is not None]
        if blocks:
            return "\n\n".join(blocks)
    raw_paths = tool_input.get("paths")
    if is_object_sequence(raw_paths) and raw_paths and all(isinstance(x, str) for x in raw_paths):
        return "\n".join(x for x in raw_paths if isinstance(x, str))
    return ""
