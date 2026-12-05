"""The TimelineItem model — one element of the rendered timeline view.

Extracted from `base/agents/history/timeline.py` (file line budget; an earlier task): the model
contains the wire fields and their metadata models. The projection logic
that builds the items stays in `base/agents/history/timeline.py`, which re-exports this class so existing
importers keep working.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

from base.agents.history.runtime_locators import BodyIdentity
from base.agents.messages.image_dimensions import ImageDimensions
from base.agents.messages.inbound_images import TimelineUploadFile
from base.agents.messages.quote import Quote
from base.agents.sdk.tally import SdkCall
from base.api_contracts.runtime_event import RuntimeBodyState


def _omitted_when_none(value: object) -> bool:
    return value is None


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
    reading_locator: str | None = Field(default=None, exclude_if=_omitted_when_none)
    model_call_ms: int | None = Field(default=None, exclude_if=_omitted_when_none)
    browser_send_id: str | None = Field(default=None, exclude_if=_omitted_when_none)
    publication_key: str | None = Field(default=None, exclude_if=_omitted_when_none)
    quote: Quote | None = None
    activity_pending: bool | None = None
    kind: Literal[
        "inbound_chat",
        "inbound_compact_summary",
        "inbound_compact_request",
        "attach",
        "agent_chat",
        "agent_code",
        "agent_reasoning",
        "code_output",
        "system_prompt",
        "system_marker",
    ]
    source: str | None = None
    payload: str  # rendered content
    created_at: str | None = None  # ISO-8601
    inbound_id: int | None = None
    # Durable source coordinates; item_id remains the frontend position key.
    # Missing/ephemeral source IDs are excluded. Only an explicitly embedded
    # inbound row ID qualifies.
    source_message_id: str | None = None
    source_inbound_id: int | None = None
    source_block_idx: int | None = None
    # The compact run this item belongs to (None elsewhere): a forced/auto
    # compact's summary message carries `meiva_compact_id`, pairing the item
    # with the live compact_started / compact_finished events (ticking
    # "Compacting" block → summary item handoff on the frontend).
    compact_id: str | None = None
    # Reasoning-block summary on `agent_reasoning` items (None elsewhere).
    # Drives the collapsed-reasoning chip ("Thought for 8s / 1.2k tokens") so
    # the user keeps a sense of the thinking without reading it.
    # `reasoning_ms` is per-block: the real wall-clock the llm node measured
    # for that thinking block (agent/graph/_callbacks.py) and persisted on the
    # message — a turn with several thinking blocks carries one value per
    # block. `reasoning_tokens` stays turn-level (usage_metadata reports one
    # total) and sits on the first thinking item only.
    reasoning_ms: int | None = None
    reasoning_tokens: int | None = None
    # Wall-clock the code ran, set only on `code_output` items (None elsewhere).
    # Read from the exec_output message's meiva_exec_ms (agent/graph/exec/node.py).
    # Drives the collapsed-output chip ("ran in 1.3s").
    exec_ms: int | None = None
    # Whether the frontend chip shows this item's wall-clock ts. True everywhere
    # except system_marker notes that read as standing context rather than
    # events (memory recall + the one-time guidance notes) — see
    # `_NO_TIMESTAMP_NOTE_TAGS`. Default True keeps every other kind unchanged.
    show_timestamp: bool = True
    # meiva:note
    # Whether an `agent_chat` item surfaces as a primary user-facing reply in the main dialog
    # stream and reply suggestions. False demotes unprefixed closing/narration text
    # from non-human background wakes into the collapsible `Details` work block while keeping it
    # inspectable and copyable.
    # meiva:link base/agents/history/docs/timeline/timeline.md
    user_facing: bool = True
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
    # legacy attach messages whose caption was a single text block (no pairing
    # information survives there).
    image_captions: list[str] | None = None
    # SDK calls the block really executed (the runtime tally, read from its
    # exec_output ToolMessage's `sdk_calls`; None until that lands / other kinds).
    sdk_calls: list[SdkCall] | None = None
    # Wall-clock the code-generation took, set only on `agent_code` items (None
    # elsewhere). Read from the AIMessage's meiva_code_ms_by_block (keyed by code
    # block_idx). Drives the detail-block chip "Wrote code for Xs".
    code_elapsed_ms: int | None = None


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
            measured_duration_ms = (
                None
                if item is None
                else item.reasoning_ms
                if item.kind == "agent_reasoning"
                else item.exec_ms
            )
            bodies.append(
                cls(
                    seq=locator.seq,
                    source_key=locator.source_key,
                    body_state=missing if item is None else RuntimeBodyState.AVAILABLE,
                    item=item,
                    measured_duration_ms=measured_duration_ms,
                )
            )
        return tuple(bodies)


class ReadingWindow(BaseModel):
    items: list[TimelineItem]
    reading_source: str | None = None
    anchor_item_id: str | None = None
    older_cursor: str | None = None
    newer_cursor: str | None = None
