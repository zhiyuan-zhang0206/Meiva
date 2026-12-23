from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, assert_never

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolCall,
)

from base.agents.messages.envelope import REPLY_SOURCE, inbound_body
from base.agents.messages.image_dimensions import (
    ImageDimensions,
    dimensions_for_data_uris,
    parse_image_dimensions_list,
)
from base.agents.messages.inbound_images import kwargs_upload_files
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.conversation.quote import Quote
from base.api_contracts.harness.values import NoteTag
from base.api_contracts.harness.values import TimelineItem as TimelineItem
from base.api_contracts.runtime_event import SdkCall
from base.host.boundary.json_values import is_object_dict
from base.lm.prompt_tags import HARNESS_XML_TAGS
from base.lm.system_note import unwrap_system_note
from meiva_harness.history.meiva_harness_source import (
    AiSourceBlock,
    ai_source_blocks,
    meiva_harness_message_identity,
)
from meiva_harness.history.sdk_calls import sdk_calls_by_tool_call_id
from meiva_harness.lm.content import message_content
from meiva_harness.messages.kwargs import (
    ExecStatus,
    MeivaMessageKwargs,
    MeivaMsgType,
    kwargs_read_time,
    read_meiva_kwargs,
)

__all__ = [
    "build_timeline_items",
]


# meiva:note
# system_marker.show_timestamp hides the ts for ambient context and the one-time guidance notes (compact reminder, SDK hint, agent reply, silent idle-continue, historical security notes, exec timeout, timezone, the to_user soft limit, skipped SDK-expand entries); heartbeats, lifecycle_* transitions, and NEW_SKILLS keep it. NEW_SKILLS stays visible deliberately: the drift note is the only place that mid-window install is visible. The split is closed over NoteTag — a new member needs an explicit decision.
# meiva:link meiva_meta_harness/agent_host/history/docs/timeline/note-timestamp-policy.md
_NO_TIMESTAMP_NOTE_TAGS = frozenset(
    {
        NoteTag.MEMORY,
        NoteTag.SKILL_RECALL,
        NoteTag.AGENT_ID,
        NoteTag.COMPACT_REMINDER,
        NoteTag.HISTORY_DUMP,
        NoteTag.SDK_HINT,
        NoteTag.MEMORY_WRITE_CHECK,
        NoteTag.TO_USER_SOFT_LIMIT,
        NoteTag.AGENT_REPLY,
        NoteTag.NON_HUMAN_WAKE,
        NoteTag.REPLY_VISIBILITY,
        NoteTag.SILENT_IDLE_CONTINUE,
        NoteTag.SECURITY,
        NoteTag.CONTEXT,
        NoteTag.PROJECT_SKILLS,
        NoteTag.PRELOADED_SKILLS,
        NoteTag.AGENT_MEMORY,
        NoteTag.INHERITED_MEMORY,
        NoteTag.EXEC_TIMEOUT,
        NoteTag.TIMEZONE,
        NoteTag.SDK_EXPAND,
    }
)


# meiva:note
# The content of a message as `message_content` hands it back: a string, or a list of strings and block dicts.
MessageContent = str | list[str | dict[str, object]]


def _unwrap_envelope(text: str) -> str:
    # Remove one outer harness XML envelope or MMH `<system_note>` wrapper; leave inner literals intact.
    for tag in HARNESS_XML_TAGS:
        unwrapped = tag.unwrap(text)
        if unwrapped is not None:
            return unwrapped
    return unwrap_system_note(text)


def _inbound_text(content: MessageContent) -> str:
    # meiva:note
    # A message's text blocks joined, each rendered as its own text: a block that is one
    # complete envelope (an attach notice, background-task notification, or MMH system note)
    # loses its outer framing, because the framing is not content the card shows.
    # meiva:link meiva_harness/agent/messages/docs/message-format.md
    from meiva_harness.lm.reasoning import content_blocks

    if isinstance(content, str):
        return _unwrap_envelope(content)
    if isinstance(content, list):
        return "\n".join(
            _unwrap_envelope(text)
            for b in content_blocks(content)
            if isinstance(b, dict)
            and b.get("type") == "text"
            and isinstance(text := b.get("text"), str)
        )
    assert_never(content)


# meiva:note
# The render is incremental-safe: `start` renders only messages[start:] while item_ids keep ABSOLUTE msg_idx (streaming SSE ids stay aligned); msg_count is ALWAYS the full len(messages) — the frontend's future-partial boundary depends on it; segment_prefix is reserved for cold-loaded compact history and prefixes local ids. An unrecognized message shape raises — fail-loud.
# meiva:link meiva_meta_harness/agent_host/history/docs/timeline/timeline.md
def build_timeline_items(
    messages: Sequence[BaseMessage],
    *,
    inputs: TimestampPolicy,
    start: int = 0,
    segment_prefix: str = "",
    sealed_positions: Collection[int] | None = None,
) -> tuple[list[TimelineItem], int]:
    items: list[TimelineItem] = []
    sdk_by_id = sdk_calls_by_tool_call_id(messages, start)
    msg_count = len(messages)
    positions = range(start, msg_count) if sealed_positions is None else sorted(sealed_positions)
    for msg_idx in positions:
        items.extend(_project_message(messages[msg_idx], msg_idx, sdk_by_id, inputs))
    _add_source_coordinates(items, messages)
    if sealed_positions is not None:
        return items, msg_count
    for item in items:
        msg_idx, _ = (int(part.removeprefix("h")) for part in item.item_id.split("."))
        msg = messages[msg_idx]
        if msg.id and msg.id.startswith("h"):
            item.item_id = msg.id
    if segment_prefix:
        items = [
            item.model_copy(update={"item_id": f"{segment_prefix}.{item.item_id}"})
            for item in items
        ]
    return items, msg_count


def _project_message(
    message: BaseMessage,
    position: int,
    sdk_by_id: dict[str, list[SdkCall]],
    inputs: TimestampPolicy,
) -> list[TimelineItem]:
    content = message_content(message)
    if isinstance(message, SystemMessage):
        return []
    kwargs = read_meiva_kwargs(message)
    if kwargs.get("meiva_msg_type") == MeivaMsgType.INBOUND:
        return [_inbound_item(position, content, kwargs)]
    return _message_items(message, position, kwargs, sdk_by_id, inputs)


def _add_source_coordinates(items: list[TimelineItem], messages: Sequence[BaseMessage]) -> None:
    for item in items:
        msg_idx, block_idx = (int(part.removeprefix("h")) for part in item.item_id.split("."))
        message = messages[msg_idx]
        identity = meiva_harness_message_identity(message)
        item.source_message_id = identity.message_id
        item.source_inbound_id = identity.inbound_id
        if identity.message_id is not None or identity.inbound_id is not None:
            item.source_block_idx = block_idx


def _message_items(
    msg: BaseMessage,
    msg_idx: int,
    kwargs: MeivaMessageKwargs,
    sdk_by_id: dict[str, list[SdkCall]],
    inputs: TimestampPolicy,
) -> list[TimelineItem]:
    raw_content = message_content(msg)
    content = raw_content if isinstance(raw_content, str) else str(raw_content)
    meiva_type = kwargs.get("meiva_msg_type")
    created_at = kwargs_read_time(kwargs)
    if meiva_type == MeivaMsgType.ATTACH:
        return [_attach_item(msg_idx, raw_content, created_at)]
    if meiva_type == MeivaMsgType.EXEC_OUTPUT:
        return [_exec_output_item(msg_idx, content, created_at, kwargs)]
    if meiva_type == MeivaMsgType.SYSTEM_NOTE:
        item = _system_note_item(msg_idx, content, kwargs.get("meiva_note_tag"), created_at)
        return [item]
    if meiva_type == MeivaMsgType.COMPACT_SUMMARY:
        return [
            _compact_item(
                msg_idx,
                "compact_summary",
                content,
                created_at,
                inputs=inputs,
            )
        ]
    if meiva_type == MeivaMsgType.COMPACT_REQUEST:
        return [
            _compact_item(
                msg_idx,
                "compact_request",
                content,
                created_at,
                inputs=inputs,
            )
        ]
    if isinstance(msg, AIMessage):
        return list(ai_message_items(msg, msg_idx, sdk_by_id))
    if isinstance(msg, HumanMessage):
        return [_fallback_human_item(msg_idx, content, created_at)]
    return []


def _inbound_image_dimensions(
    raw_content: MessageContent,
    kwargs: MeivaMessageKwargs,
    expected_len: int,
) -> list[ImageDimensions | None] | None:
    parsed = parse_image_dimensions_list(kwargs.get("meiva_image_dimensions"))
    if parsed is not None and len(parsed) == expected_len:
        return parsed
    data_uris = _attach_images(raw_content)
    if data_uris is None or len(data_uris) != expected_len:
        return None
    return dimensions_for_data_uris(data_uris)


def _inbound_item(
    msg_idx: int,
    raw_content: MessageContent,
    kwargs: MeivaMessageKwargs,
) -> TimelineItem:
    embedded_id = None
    if "meiva_inbound_id" in kwargs:
        embedded_id = kwargs["meiva_inbound_id"]
        if type(embedded_id) is not int or embedded_id <= 0:
            raise ValueError(
                f"inbound meiva_inbound_id must be a positive int, got {embedded_id!r}"
            )
    images = kwargs.get("meiva_image_urls") or None
    image_dimensions = (
        _inbound_image_dimensions(raw_content, kwargs, len(images)) if images else None
    )
    return TimelineItem(
        item_id=f"{msg_idx}.0",
        kind="user_message",
        source="user" if kwargs.get("meiva_source") == REPLY_SOURCE else kwargs.get("meiva_source"),
        # meiva:note
        # The card shows the original text and credits the person who answered a question.
        # meiva:link meiva_harness/agent/messages/docs/message-format.md
        payload=kwargs.get("meiva_quote_body", _inbound_payload(raw_content, kwargs)),
        quote=Quote.model_validate(kwargs["meiva_quote"]) if "meiva_quote" in kwargs else None,
        created_at=kwargs_read_time(kwargs),
        inbound_id=embedded_id,
        browser_send_id=kwargs.get("meiva_browser_send_id"),
        images=images,
        image_dimensions=image_dimensions,
        files=kwargs_upload_files(kwargs.get("meiva_upload_files")),
    )


# meiva:note
# The writer's offset refers to its first text block, before any framing is
# removed. A missing or out-of-range offset is an old stored shape and raises.
def _inbound_payload(content: MessageContent, kwargs: MeivaMessageKwargs) -> str:
    texts: list[str] = []
    if isinstance(content, str):
        texts.append(content)
    else:
        for block in content:
            if isinstance(block, str):
                texts.append(block)
            elif block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    texts.append(text)
    if not texts:
        return ""
    start = kwargs.get("meiva_inbound_body_start")
    if type(start) is not int or not 0 <= start <= len(texts[0]):
        raise ValueError(
            "inbound meiva_inbound_body_start must be an int in "
            f"[0, {len(texts[0])}], got {start!r}"
        )
    texts[0] = inbound_body(texts[0], source=kwargs.get("meiva_source") or "", body_start=start)
    return "\n".join(texts)


def _attach_images(content: MessageContent) -> list[str] | None:
    if not isinstance(content, list):
        return None
    urls: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "image_url":
            continue
        image_url = block.get("image_url")
        if not is_object_dict(image_url):
            continue
        url = image_url.get("url")
        if isinstance(url, str) and url.startswith("data:"):
            urls.append(url)
    return urls or None


# meiva:link meiva_meta_harness/agent_host/history/docs/timeline/timeline.md
def _attach_image_captions(content: MessageContent) -> list[str] | None:
    from meiva_harness.lm.reasoning import content_blocks

    if not isinstance(content, list):
        return None
    blocks = content_blocks(content)
    if _attach_images(content) is None:
        return None
    captions: list[str] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, dict) or block.get("type") != "image_url":
            continue
        image_url = block.get("image_url")
        url = image_url.get("url") if is_object_dict(image_url) else None
        if not (isinstance(url, str) and url.startswith("data:")):
            continue
        previous = blocks[index - 1] if index > 1 else None
        if not (isinstance(previous, dict) and previous.get("type") == "text"):
            raise ValueError("attach image has no per-image caption block")
        caption = previous.get("text")
        if not isinstance(caption, str):
            raise TypeError("attach caption block text must be a string")
        captions.append(caption)
    return captions or None


def _attach_item(msg_idx: int, raw_content: MessageContent, created_at: str | None) -> TimelineItem:
    images = _attach_images(raw_content)
    return TimelineItem(
        item_id=f"{msg_idx}.0",
        kind="system_note",
        note_type="attach",
        note_harness="meiva",
        source="attach",
        payload=_inbound_text(raw_content),
        created_at=created_at,
        inbound_id=None,
        images=images,
        image_dimensions=dimensions_for_data_uris(images),
        image_captions=_attach_image_captions(raw_content),
    )


def _exec_failed(status: str | None) -> bool | None:
    """Messages written before `meiva_exec_status` existed say nothing."""
    if status is None:
        return None
    match ExecStatus(status):
        case ExecStatus.COMPLETED | ExecStatus.HALTED:
            return False
        case ExecStatus.FAILED | ExecStatus.TIMED_OUT | ExecStatus.CANCELLED:
            return True
        case ExecStatus.NOT_RUN | ExecStatus.UNKNOWN:
            return None


def _exec_output_item(
    msg_idx: int, content: str, created_at: str | None, kwargs: MeivaMessageKwargs
) -> TimelineItem:
    return TimelineItem(
        item_id=f"{msg_idx}.0",
        kind="tool_call_output",
        source=None,
        payload=content,
        created_at=created_at,
        inbound_id=None,
        measured_duration_ms=kwargs.get("meiva_exec_ms"),
        tool_is_error=_exec_failed(kwargs.get("meiva_exec_status")),
    )


def _system_note_item(
    msg_idx: int, content: str, note_tag: str | None, created_at: str | None
) -> TimelineItem:
    return TimelineItem(
        item_id=f"{msg_idx}.0",
        kind="system_note",
        source=note_tag,
        payload=_unwrap_envelope(content),
        created_at=created_at,
        inbound_id=None,
        show_timestamp=note_tag not in _NO_TIMESTAMP_NOTE_TAGS,
    )


def _compact_item(
    msg_idx: int,
    note_type: Literal["compact_summary", "compact_request"],
    content: str,
    created_at: str | None,
    *,
    inputs: TimestampPolicy,
) -> TimelineItem:
    ts = f" {inputs.now_stamp()}" if inputs.timestamps_enabled else ""
    label = "Compact summary" if note_type == "compact_summary" else "Compact request"
    return TimelineItem(
        item_id=f"{msg_idx}.0",
        kind="system_note",
        note_type=note_type,
        note_harness="meiva",
        source=note_type,
        payload=f"{label}{ts}:\n\n{_unwrap_envelope(content)}",
        created_at=created_at,
        inbound_id=None,
    )


# meiva:link meiva_meta_harness/agent_host/history/docs/timeline/timeline.md
def _fallback_human_item(msg_idx: int, content: str, created_at: str | None) -> TimelineItem:
    return TimelineItem(
        item_id=f"{msg_idx}.0",
        kind="system_note",
        source=None,
        payload=_unwrap_envelope(content),
        created_at=created_at,
        inbound_id=None,
    )


def ai_message_items(
    msg: AIMessage,
    msg_idx: int,
    sdk_by_id: Mapping[str, list[SdkCall]],
) -> list[TimelineItem]:
    out: list[TimelineItem] = []
    kwargs = read_meiva_kwargs(msg)
    created_at = kwargs_read_time(kwargs)
    non_human_wake = bool(kwargs.get("meiva_non_human_wake"))
    explicit_visibility = bool(kwargs.get("meiva_explicit_visibility"))
    delivery_mode = kwargs.get("meiva_user_delivery_mode")
    reasoning_ms_by_block = kwargs.get("meiva_reasoning_ms_by_block")
    from meiva_harness.lm.reasoning import extract_reasoning_tokens

    reasoning_tokens = (
        extract_reasoning_tokens(msg.usage_metadata, content=message_content(msg)) or None
    )
    reasoning_attached = False
    blocks = ai_source_blocks(msg)
    block_ctx = _AiBlockContext(
        msg_idx=msg_idx,
        created_at=created_at,
        reasoning_ms_by_block=reasoning_ms_by_block,
        reasoning_tokens=reasoning_tokens,
        non_human_wake=non_human_wake,
        explicit_visibility=explicit_visibility,
        delivery_mode=delivery_mode,
    )
    for block in blocks:
        item, reasoning_attached = _content_block_item(
            block, block_ctx, reasoning_attached=reasoning_attached
        )
        if item is not None:
            out.append(item)

    content_indices = {block.index for block in blocks}
    out.extend(_tool_call_items(msg, msg_idx, content_indices, created_at, sdk_by_id))
    return out


@dataclass(frozen=True)
class _AiBlockContext:
    msg_idx: int
    created_at: str | None
    reasoning_ms_by_block: Mapping[str, int] | None
    reasoning_tokens: int | None
    non_human_wake: bool
    explicit_visibility: bool
    delivery_mode: str | None


def _delivery_mode(value: str | None) -> Literal["naive", "prefix"] | None:
    if value is None:
        return None
    if value == "naive":
        return "naive"
    if value == "prefix":
        return "prefix"
    raise ValueError(f"Unsupported delivery_mode: {value!r}")


def _chat_item(ctx: _AiBlockContext, block_idx: int, raw_text: str) -> TimelineItem:
    return TimelineItem(
        item_id=f"{ctx.msg_idx}.{block_idx}",
        kind="assistant_message",
        source=None,
        payload=raw_text,
        created_at=ctx.created_at,
        inbound_id=None,
        reply_mode=_delivery_mode(ctx.delivery_mode),
        non_human_wake=ctx.non_human_wake,
        explicit_visibility=ctx.explicit_visibility,
    )


# meiva:link meiva_meta_harness/agent_host/history/docs/timeline/timeline.md
def _content_block_item(
    block: AiSourceBlock,
    ctx: _AiBlockContext,
    *,
    reasoning_attached: bool,
) -> tuple[TimelineItem | None, bool]:
    block_idx = block.index
    if block.text is None:
        return None, reasoning_attached
    if block.reasoning:
        block_reasoning_ms = (
            None
            if ctx.reasoning_ms_by_block is None
            else ctx.reasoning_ms_by_block.get(str(block_idx))
        )
        item = TimelineItem(
            item_id=f"{ctx.msg_idx}.{block_idx}",
            kind="reasoning",
            source=None,
            payload=block.text,
            created_at=ctx.created_at,
            inbound_id=None,
            measured_duration_ms=block_reasoning_ms,
            reasoning_tokens=None if reasoning_attached else ctx.reasoning_tokens,
        )
        return item, True
    return _chat_item(ctx, block_idx, block.text), reasoning_attached


def _tool_call_code_and_source(
    tc: ToolCall, sdk_calls: list[SdkCall] | None
) -> tuple[str, str | None]:
    args = tc.get("args")
    code = (
        raw_code if isinstance(args, dict) and isinstance(raw_code := args.get("code"), str) else ""
    )
    tc_name = tc.get("name")
    tool_source = (
        tc_name if isinstance(tc_name, str) and tc_name and tc_name != "execute_code" else None
    )
    if tool_source is None and sdk_calls:
        first_method = sdk_calls[0].method
        if first_method and not first_method.startswith("meiva."):
            tool_source = first_method
    if tool_source is not None:
        code = code.removeprefix(f"# {tool_source}\n")
    return code, tool_source


# meiva:link meiva_meta_harness/agent_host/history/docs/timeline/timeline.md
def _tool_call_items(
    msg: AIMessage,
    msg_idx: int,
    content_indices: set[int],
    created_at: str | None,
    sdk_by_id: Mapping[str, list[SdkCall]],
) -> list[TimelineItem]:
    out: list[TimelineItem] = []
    tool_calls: list[ToolCall] = getattr(msg, "tool_calls", None) or []
    for ordinal, tc in enumerate(tool_calls):
        sdk_calls = sdk_by_id.get(tc.get("id") or "")
        code, tool_source = _tool_call_code_and_source(tc, sdk_calls)
        code_block_idx = len(content_indices) + ordinal
        out.append(
            TimelineItem(
                item_id=f"{msg_idx}.{code_block_idx}",
                kind="tool_call",
                source=tool_source,
                payload=code,
                created_at=created_at,
                inbound_id=None,
                sdk_calls=sdk_calls,
            )
        )
    return out
