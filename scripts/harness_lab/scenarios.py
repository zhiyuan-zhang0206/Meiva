"""Declarative synthetic scenarios for local Fake LLM API testing.

Every prompt, reasoning block, assistant text, tool call, and error payload in this module is
synthesized in code so recorded transcripts never carry real user or production data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type BlockKind = Literal["thinking", "text", "tool_use"]


@dataclass(frozen=True, slots=True)
class ContentBlock:
    """One synthetic content block returned in a model message."""

    kind: BlockKind
    text: str = ""
    signature: str = "synthetic-sig"
    tool_id: str = ""
    tool_name: str = ""
    tool_input: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class TurnStep:
    """One synthetic model response within a scenario."""

    blocks: tuple[ContentBlock, ...]
    stop_reason: str = "end_turn"
    input_tokens: int = 12
    output_tokens: int = 8
    pause_after_first_delta: bool = False
    pause_timeout_seconds: float = 30.0


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """Structured HTTP error response emitted by the fake server."""

    status_code: int
    error_type: str
    message: str
    retry_after: str | None = None


@dataclass(frozen=True, slots=True)
class Scenario:
    """A complete programmable Fake LLM scenario."""

    name: str
    description: str
    prompt: str
    model: str = "claude-fake"
    steps: tuple[TurnStep, ...] = ()
    error: ErrorSpec | None = None
    drop_sse_attempts: int = 0
    sse_chunk_size: int = 0
    steer_prompt: str | None = None


SCENARIOS: dict[str, Scenario] = {
    "multi_block_thinking": Scenario(
        name="multi_block_thinking",
        description="Thinking block followed by hidden and displayed text blocks.",
        prompt="Summarize the synthetic check in one displayed line.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(kind="thinking", text="Planning a brief synthetic answer."),
                    ContentBlock(kind="text", text="MEIVA_HIDE_FROM_USER\nChecking internal note."),
                    ContentBlock(
                        kind="text", text="MEIVA_DISPLAY_TO_USER\nSynthetic check passed."
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "non_streaming_fallback": Scenario(
        name="non_streaming_fallback",
        description=(
            "Drops the first SSE stream before message_stop so the CLI falls back to "
            "a non-streaming JSON request."
        ),
        prompt="Run the synthetic fallback probe.",
        drop_sse_attempts=1,
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(kind="thinking", text="First SSE attempt was dropped."),
                    ContentBlock(
                        kind="text", text="MEIVA_DISPLAY_TO_USER\nFallback response complete."
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "tool_use_and_steer": Scenario(
        name="tool_use_and_steer",
        description="Calls a shell tool, then handles a follow-up/steered input.",
        prompt="Run echo step-one with the shell tool.",
        steer_prompt="Also confirm the synthetic follow-up line.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(kind="thinking", text="Calling Bash for synthetic output."),
                    ContentBlock(kind="text", text="MEIVA_HIDE_FROM_USER\nRunning shell step."),
                    ContentBlock(
                        kind="tool_use",
                        tool_id="toolu_synth_01",
                        tool_name="Bash",
                        tool_input={"command": "echo step-one"},
                    ),
                ),
                stop_reason="tool_use",
            ),
            TurnStep(
                blocks=(
                    ContentBlock(kind="thinking", text="Tool result arrived; concluding."),
                    ContentBlock(
                        kind="text",
                        text="MEIVA_DISPLAY_TO_USER\nObserved step-one and follow-up confirmed.",
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "parallel_tool_calls": Scenario(
        name="parallel_tool_calls",
        description="Emits two parallel tool_use blocks in one assistant message.",
        prompt="Run echo alpha and echo beta in parallel.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(kind="thinking", text="Issuing two parallel shell commands."),
                    ContentBlock(
                        kind="tool_use",
                        tool_id="toolu_synth_a",
                        tool_name="Bash",
                        tool_input={"command": "echo alpha"},
                    ),
                    ContentBlock(
                        kind="tool_use",
                        tool_id="toolu_synth_b",
                        tool_name="Bash",
                        tool_input={"command": "echo beta"},
                    ),
                ),
                stop_reason="tool_use",
            ),
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="MEIVA_DISPLAY_TO_USER\nBoth alpha and beta completed.",
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "api_error_400": Scenario(
        name="api_error_400",
        description="Returns a structured HTTP 400 invalid_request_error.",
        prompt="Trigger a synthetic 400 error.",
        error=ErrorSpec(
            status_code=400,
            error_type="invalid_request_error",
            message="Synthetic invalid request payload.",
        ),
    ),
    "api_error_429": Scenario(
        name="api_error_429",
        description="Returns a structured HTTP 429 rate_limit_error with Retry-After.",
        prompt="Trigger a synthetic 429 rate limit error.",
        error=ErrorSpec(
            status_code=429,
            error_type="rate_limit_error",
            message="Synthetic rate limit exceeded.",
            retry_after="1",
        ),
    ),
    "model_not_found": Scenario(
        name="model_not_found",
        description="Returns a structured HTTP 404 not_found_error.",
        prompt="Trigger a synthetic model not found error.",
        model="claude-nonexistent-fake",
        error=ErrorSpec(
            status_code=404,
            error_type="not_found_error",
            message="Synthetic model not found.",
        ),
    ),
    "slow_stream_interrupt": Scenario(
        name="slow_stream_interrupt",
        description="Emits the first SSE delta and then pauses until released or disconnected.",
        prompt="Stream a synthetic response slowly for interrupt testing.",
        sse_chunk_size=12,
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text=(
                            "MEIVA_DISPLAY_TO_USER\nFirst chunk arrived; "
                            "waiting for release before finishing."
                        ),
                    ),
                ),
                stop_reason="end_turn",
                pause_after_first_delta=True,
                pause_timeout_seconds=30.0,
            ),
        ),
    ),
}


def get_scenario(name: str) -> Scenario:
    """Return a built-in synthetic scenario by name."""
    try:
        return SCENARIOS[name]
    except KeyError as error:
        available = ", ".join(sorted(SCENARIOS))
        raise ValueError(f"Unknown scenario {name!r}; expected one of: {available}") from error
