"""LLM streaming observer: per-block timing facts measured while the stream flows.

Stream chunk shapes (we always `bind_tools(...)` so
`coerce_content_to_string=False` — content is list-of-blocks, not string):

| chunk shape                                              | observed as               |
|----------------------------------------------------------|---------------------------|
| `content=[{"type":"text", "text":"..."}]`                | text block activity       |
| `content=[{"type":"thinking", "thinking":"..."}]`        | reasoning block timing    |
| `content=[{"type":"thinking", "signature":"..."}]`       | skip (no visible text)    |
| `tool_call_chunks=[{"args":"...JSON frag..."}]`          | code block activity       |
| `content=""` or `[]` (message_start / usage frame)        | no-op                     |

Code uses `tool_call_chunks[].args` to accumulate JSON fragments and
`parse_partial_json` to read the current value of the "code" field —
`tool_call_chunks` is langchain's standardized args view, present for every
provider regardless of whether the tool call also appears as a content block
(anthropic `tool_use`) or only here (gemini / openai). Providers differ on the
chunk's `index`: anthropic sets the `tool_use` content_block_index, gemini
leaves it `None`. The code block_idx is therefore computed locally (number of
text/thinking content blocks + the tool call's first-appearance ordinal),
matching the committed snapshot rule in `meiva_harness/history/timeline.py`
rather than trusting the raw index.

What the observer measures is stamped on the committed AIMessage by `llm_node`:
the per-block "thought for X seconds", the per-block end time and the call's
latency and decode window. Each flowing chunk also marks turn progress for the host's
stall guard.

**Why not use LangChain `AsyncCallbackHandler`**: ChatAnthropic with tools
bound never triggers `on_llm_new_token` (`isinstance(content, str)` is
always False, see `langchain_anthropic/chat_models.py:1267`). `llm_node`
calls `process_chunk` / `finish` inline in the stream loop — control flow is
explicit and does not depend on framework internal callback timing.

Per-call instance: `llm_node` creates a new one on each entry.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import TypeGuard
from uuid import UUID

from langchain_core.messages import AIMessageChunk
from langchain_core.messages.tool import ToolCallChunk
from langchain_core.utils.json import parse_partial_json

from base.host.boundary.untyped import object_of
from meiva_harness.context.turn.progress import TurnProgress
from meiva_harness.lm.reasoning import to_canonical_reasoning


def _is_str_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


class StreamObserver:
    """Per-call streaming observer: chat text / reasoning / tool args → timing facts.

    Caller invokes `process_chunk(chunk, now)` per `AIMessageChunk` arriving from
    `astream`, then `finish()` once after the stream completes. State is
    per-instance — reuse across LLM calls is unsupported.
    """

    def __init__(
        self,
        agent_id: UUID,
        turn_progress: TurnProgress,
        *,
        now_utc: Callable[[], datetime] | None = None,
        on_chunk: Callable[[AIMessageChunk], None] | None = None,
    ) -> None:
        self._agent_id = agent_id
        self._on_chunk = on_chunk
        self._turn_progress = turn_progress
        self._now_utc: Callable[[], datetime] | None = now_utc
        self._active_block_idx: int | None = None
        self._block_ended_at: dict[int, datetime] = {}
        # Per reasoning block (keyed by content block_idx): monotonic ts of the
        # first and last thinking token seen for that block. Each block's
        # (last - first) delta is its own "thought for X seconds", persisted
        # per-block on the AIMessage by llm_node so a timeline reload shows the
        # real duration. Keying per block is model-agnostic: a provider that
        # interleaves thinking and text across several blocks gets one timer
        # per block, so the text streamed between two thinking blocks is never
        # folded into a thinking duration. Empty until a block streams a token.
        self._reasoning_first_ts: dict[int, float] = {}
        self._reasoning_last_ts: dict[int, float] = {}
        # Distinct content-block indices seen for text/thinking blocks. Its
        # size is the offset where tool-call code blocks begin, matching the
        # committed snapshot rule in meiva_harness/history/timeline.py: a tool call always
        # follows all narration/reasoning (it terminates the turn), so by the
        # time a tool_call_chunk arrives this set is final.
        self._content_block_indices: set[int] = set()
        # tool_call grouping key -> resolved code block_idx. The key groups the
        # fragments of one tool call: anthropic streams args across many chunks
        # sharing an `index`; gemini sends one chunk per call with `index=None`
        # but a stable `id`. Ordinal = first-appearance order; block_idx offsets
        # past the content blocks so code never collides with text/thinking.
        self._tool_block_idx: dict[object, int] = {}
        # tool_call args JSON fragment accumulator — bucketed by the resolved
        # code block_idx, so multiple tool calls don't cross-pollute. Each buf
        # carries the already-seen code length, so only a code increment marks
        # the block active.
        self._args_bufs: dict[int, str] = {}
        self._code_seen: dict[int, int] = {}
        # Whole-call wall-clock (ms) from request start to stream completion,
        # stamped by `meiva_harness.agent.graph.llm._stream.stream_llm` after the
        # call succeeds (retries included). Consumed by
        # `_finalize_turn_observability` → `log_llm_usage(latency_ms=...)` so
        # the llm_usage event carries per-call latency for the ops
        # monitor panel. None until a call completes.
        self.llm_latency_ms: float | None = None
        # Decode-stage wall-clock: last-chunk arrival minus first-chunk arrival
        # (monotonic, measured in `consume_stream_with_stall_timeout`),
        # i.e. pure generation time excluding network / queue / prefill — the
        # denominator of the ops panel "spawn-stage output TPS". None until a
        # call completes; stays None for empty streams
        # (no honest window → NULL in the payload, never a fake
        # number). Stamped after the last successful attempt.
        self.llm_decode_ms: float | None = None

    # meiva:note
    # `now` is the monotonic arrival time of the chunk. Every first/last-token stamp of this
    # chunk is taken from it, so the per-block "thought for X seconds" is a function of the
    # arrival times the caller measured, not of when the observer ran.
    def process_chunk(self, chunk: AIMessageChunk, now: float) -> None:
        """Observe one streaming chunk.

        text / reasoning / code judged independently along three paths: when
        the same chunk carries reasoning + tool_use simultaneously (content
        block boundary chunk) or multi-block cases, all three paths fire
        without exclusion.

        Reasoning may arrive via canonical `thinking` content blocks
        (ReasoningContentChatModel / Anthropic / Gemini) or via
        `additional_kwargs["reasoning_content"]` (ChatMoonshot).
        Both paths are handled — the `additional_kwargs` variant uses
        block_idx=0 since the reasoning is not embedded in content blocks.
        """
        # A flowing chunk is turn activity: without this mark a model that
        # streams one long reasoning/text block for longer than the stall
        # budget — no node completes, no LLM step finishes — would read as
        # "no progress" and be aborted by the hosted stall guard mid-stream.
        self._turn_progress.mark(self._agent_id)
        if self._on_chunk is not None:
            self._on_chunk(chunk)
        self._process_content(chunk.content, now)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
        self._process_additional_reasoning(chunk.additional_kwargs, now)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
        # tool_call_chunks is list[ToolCallChunk] TypedDict (not list[dict]),
        # list type covariance makes the helper-receive type mismatch — inline
        # handle to avoid a type cast
        for tcc in chunk.tool_call_chunks or []:
            block_idx = self._tool_block_idx_for(tcc)
            args_frag = tcc.get("args") or ""
            if not args_frag:
                continue
            self._args_bufs[block_idx] = self._args_bufs.get(block_idx, "") + args_frag
            self._observe_code_increment(block_idx)

    def _process_additional_reasoning(
        self, additional_kwargs: Mapping[str, object], now: float
    ) -> None:
        """Observe reasoning from `additional_kwargs["reasoning_content"]`.

        The community ChatMoonshot package carries reasoning in
        `additional_kwargs` rather than canonical content blocks. Each chunk
        carries the raw delta fragment (not accumulated), observed at
        block_idx=0 — the same block_idx used by the timeline for
        additional_kwargs reasoning.

        Empty / missing / non-string values are no-ops.
        """
        reasoning = (additional_kwargs or {}).get("reasoning_content")
        if not reasoning or not isinstance(reasoning, str):
            return
        self._content_block_indices.add(0)
        self._observe_reasoning(0, now)

    def _tool_block_idx_for(self, tcc: ToolCallChunk) -> int:
        """Resolve the code block_idx for one tool_call_chunk, grouping the
        chunk fragments of the same tool call and offsetting past content blocks.

        Grouping key is the chunk's `index` when set (anthropic shares it across
        the call's arg-delta chunks), else its `id` (gemini emits one chunk per
        call with `index=None`). The first chunk of each distinct call claims the
        next code slot: `len(content blocks seen) + <calls seen so far>`. Cached
        so later chunks of the same call resolve to the same block_idx.
        """
        raw_index = tcc.get("index")
        key: object = raw_index if raw_index is not None else tcc.get("id")
        if key not in self._tool_block_idx:
            self._tool_block_idx[key] = len(self._content_block_indices) + len(self._tool_block_idx)
        return self._tool_block_idx[key]

    def finish(self) -> None:
        """Observe the last code increments and close the active block's end time.

        Partial JSON is sometimes valid only at the last fragment of the stream,
        so the remaining code increments are read once more here.
        """
        for block_idx in list(self._args_bufs.keys()):
            self._observe_code_increment(block_idx)
        if self._active_block_idx is not None and self._now_utc is not None:
            self._block_ended_at[self._active_block_idx] = self._now_utc()
            self._active_block_idx = None

    def _process_content(self, content: str | Sequence[object], now: float) -> None:
        """Process chunk.content: string (OpenAI-compatible providers, block_idx=0)
        or list of blocks. Records each text/thinking block's index in
        `_content_block_indices` so the tool-call code offset matches the
        committed snapshot.

        Provider-native reasoning blocks are first folded to the canonical
        `thinking` shape (`meiva_harness.lm.reasoning`), so this method only ever sees
        text / thinking — it never branches on provider."""
        content = to_canonical_reasoning(content)
        if isinstance(content, str):
            if content:
                self._content_block_indices.add(0)
                self._touch_block(0)
            return
        for block in content:
            if not _is_str_object_dict(block):
                continue
            raw_idx = block.get("index", 0)
            block_idx = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else 0
            btype = block.get("type")
            if btype == "text":
                self._content_block_indices.add(block_idx)
                text = block.get("text")
                if isinstance(text, str) and text:
                    self._touch_block(block_idx)
            elif btype == "thinking":
                # signature_delta also produces type=thinking but only carries
                # the "signature" field, no "thinking" — signature is an opaque
                # verifier issued by the server, not user-visible text, skip it.
                # Still counts toward the content-block offset (it shares its
                # thinking block's index, so the set dedupes).
                self._content_block_indices.add(block_idx)
                thinking = block.get("thinking")
                if isinstance(thinking, str) and thinking:
                    self._observe_reasoning(block_idx, now)

    def _touch_block(self, block_idx: int) -> None:
        if (
            self._active_block_idx is not None
            and self._active_block_idx != block_idx
            and self._now_utc is not None
        ):
            self._block_ended_at[self._active_block_idx] = self._now_utc()
        self._active_block_idx = block_idx

    @property
    def block_ended_at(self) -> dict[int, datetime]:
        return dict(self._block_ended_at)

    @property
    def reasoning_ms_by_block(self) -> dict[int, int]:
        """Per-block thinking wall-clock in milliseconds, keyed by block_idx.

        Each entry = (last thinking token - first thinking token) for that
        block. Empty when this call produced no thinking. A turn that
        interleaves several thinking blocks yields one entry per block, so the
        text streamed between them is never folded into a thinking duration —
        the measurement does not assume thinking precedes all text. The tail
        gap between a block's last thinking token and the next block's start is
        negligible, so each value is the user-facing "thought for X seconds"
        for that block.
        """
        return {
            block_idx: int((self._reasoning_last_ts[block_idx] - first) * 1000)
            for block_idx, first in self._reasoning_first_ts.items()
        }

    def _observe_reasoning(self, block_idx: int, now: float) -> None:
        self._touch_block(block_idx)
        if block_idx not in self._reasoning_first_ts:
            self._reasoning_first_ts[block_idx] = now
        self._reasoning_last_ts[block_idx] = now

    def _observe_code_increment(self, block_idx: int) -> None:
        """Read the current value of the "code" field from the block's
        accumulated args buf; a grown value marks the code block active.

        parse_partial_json failure / haven't reached "code" key yet / value not
        a string all no-op — try again on the next fragment. An unchanged value
        is also a no-op.
        """
        buf = self._args_bufs.get(block_idx, "")
        if not buf:
            return
        try:
            partial = object_of(parse_partial_json, buf)
        except json.JSONDecodeError:
            return
        if not _is_str_object_dict(partial):
            return
        code_so_far = partial.get("code")
        if not isinstance(code_so_far, str):
            return
        if len(code_so_far) <= self._code_seen.get(block_idx, 0):
            return
        self._touch_block(block_idx)
        self._code_seen[block_idx] = len(code_so_far)
