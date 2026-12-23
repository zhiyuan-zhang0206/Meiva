"""The TimelineItem model — one element of the rendered timeline view.

The projection logic stays in `meiva_harness/history/timeline.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

from base.api_contracts.runtime_event import (
    BodyIdentity,
    ImageDimensions,
    Quote,
    RuntimeBodyState,
    SdkCall,
    TimelineUploadFile,
)


def _omitted_when_none(value: object) -> bool:
    return value is None


def work_item_id(kind: str, key: str) -> str:
    """The id of a work item, the same for its live events and its record."""
    return f"{kind}:{sha256(key.encode(errors='surrogatepass')).hexdigest()}"


class TimelineItem(BaseModel):
    """One element of a timeline view: of LangGraph state.messages for the
    built-in harness, using the inbound_messages table as a timestamp anchor
    and impersonation history expanded at its checkpoint marker, or of a CLI's
    session record for an external one (ids `h<offset>.<n>`).

    `item_id` is the stable key coordinating frontend timeline with
    streaming SSE; the current segment uses `f"{msg_idx}.{block_idx}"`
    (msg_idx = position in state.messages; for other message types
    block_idx=0). Cold-loaded compact history prefixes that local position
    with `s<rank>.<boundary_checkpoint_id>.`; it never enters the live SSE
    merge path. Items of a harness epoch before the agent's current one
    (an earlier harness the agent switched away from) carry the further
    prefix `e<seq>.`, and the synthesized switch marker is `e<seq>.sw`; the
    current epoch's ids are never prefixed. For an
    AIMessage, text/thinking are content blocks (block_idx = their content
    position) and each tool call gets `block_idx = <number of text/thinking
    content blocks> + <ordinal in msg.tool_calls>` — a provider-agnostic
    rule derived from langchain's normalized `tool_calls` view, so it holds
    whether the provider carries tool calls inside `content` (anthropic
    `tool_use` blocks) or only in the separate `tool_calls` list
    (gemini / openai). During streaming, the frontend uses `*_start`
    event's `item_id` to create items; after commit, the same rule
    recomputes id, and matching ids on both sides means the same logical
    item. On merge, the snapshot version wins, avoiding race bugs from
    ts-heuristic matching.
    """

    item_id: str
    browser_send_id: str | None = Field(default=None, exclude_if=_omitted_when_none)
    publication_key: str | None = Field(default=None, exclude_if=_omitted_when_none)
    quote: Quote | None = None
    activity_pending: bool | None = None
    kind: Literal[
        "user_message",
        "assistant_message",
        "reasoning",
        "tool_call",
        "tool_call_output",
        "system_note",
    ]
    note_type: str | None = Field(default=None, exclude_if=_omitted_when_none)
    note_harness: str | None = Field(default=None, exclude_if=_omitted_when_none)
    source: str | None = None
    payload: str  # rendered content
    created_at: str | None = None  # ISO-8601
    started_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    ended_at: str | None = Field(default=None, exclude_if=_omitted_when_none)
    inbound_id: int | None = None
    # Durable source coordinates; item_id remains the frontend position key.
    # Missing/ephemeral source IDs are excluded. Only an explicitly embedded
    # inbound row ID qualifies.
    source_message_id: str | None = None
    source_inbound_id: int | None = None
    source_block_idx: int | None = None
    reasoning_tokens: int | None = None
    measured_duration_ms: int | None = Field(default=None, exclude=True)
    # Whether the frontend chip shows this item's wall-clock ts. True everywhere
    # except system_marker notes that read as standing context rather than
    # events (memory recall + the one-time guidance notes) — see
    # `_NO_TIMESTAMP_NOTE_TAGS`. Default True keeps every other kind unchanged.
    show_timestamp: bool = True
    # Objective reply provenance used by stateless read-time visibility classification.
    # Persisted `payload` stores the raw, unmutated text emitted by the model or harness.
    reply_mode: Literal["naive", "prefix", "bridge"] | None = Field(
        default=None, exclude_if=_omitted_when_none
    )
    non_human_wake: bool | None = Field(default=None, exclude_if=_omitted_when_none)
    explicit_visibility: bool | None = Field(default=None, exclude_if=_omitted_when_none)
    # Image urls on a multimodal `inbound_chat` / `attach` item (None
    # elsewhere): inbound_chat = gateway-relative urls from meiva_image_urls
    # (via assetUrl); attach = data URIs from content blocks (rendered raw).
    images: list[str] | None = None
    image_dimensions: list[ImageDimensions | None] | None = None
    files: list[TimelineUploadFile] | None = None
    # Per-image caption lines on an `attach` item, aligned 1:1 with `images`:
    # the backend-generated "- [N] name (mime, size) — \"label\"" line that
    # precedes each image block in the message content, so the frontend can
    # interleave every thumbnail with its own label. None on other kinds and on
    # attach items with no exposed image.
    image_captions: list[str] | None = None
    # SDK calls the block really executed (the runtime tally, read from its
    # exec_output ToolMessage's `sdk_calls`; None until that lands / other kinds).
    sdk_calls: list[SdkCall] | None = None
    # Whether the call a `tool_call_output` answers failed: an error, a refusal or an
    # interruption. None on other kinds, and while the outcome is unknown (still running,
    # moved to the background, never run, or written by a source that did not record it).
    tool_is_error: bool | None = Field(default=None, exclude_if=_omitted_when_none)


class ResolvedTimelineBody(BodyIdentity):
    body_state: RuntimeBodyState
    item: TimelineItem | None = None
    measured_duration_ms: int | None = Field(default=None, exclude_if=_omitted_when_none)

    @model_validator(mode="after")
    def check_body(self) -> Self:
        if (self.body_state is RuntimeBodyState.AVAILABLE) != (self.item is not None):
            raise ValueError("Only available results carry timeline items")
        return self

    @classmethod
    def for_locators(
        cls,
        locators: Sequence[BodyIdentity],
        missing: RuntimeBodyState,
        items: Mapping[str, TimelineItem] | None = None,
    ) -> tuple[Self, ...]:
        found = items or {}
        bodies: list[Self] = []
        for locator in locators:
            item = found.get(locator.seq)
            bodies.append(
                cls(
                    seq=locator.seq,
                    source_key=locator.source_key,
                    body_state=missing if item is None else RuntimeBodyState.AVAILABLE,
                    item=item,
                    measured_duration_ms=None if item is None else item.measured_duration_ms,
                )
            )
        return tuple(bodies)
