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
class ErrorSpec:
    """Structured HTTP error response emitted by the fake server."""

    status_code: int
    error_type: str
    message: str
    retry_after: str | None = None
    extra_headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class TurnStep:
    """One synthetic model response or injected fault within a scenario."""

    blocks: tuple[ContentBlock, ...] = ()
    stop_reason: str = "end_turn"
    input_tokens: int = 12
    output_tokens: int = 8
    pause_after_first_delta: bool = False
    pause_timeout_seconds: float = 30.0
    error: ErrorSpec | None = None
    truncate_sse_after_deltas: int = 0
    extra_sse_events: tuple[tuple[str | None, dict[str, object]], ...] = ()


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
    "api_error_429_transient": Scenario(
        name="api_error_429_transient",
        description="Emits one HTTP 429 with Retry-After and rate-limit headers, then recovers.",
        prompt="Run a synthetic transient 429 recovery check.",
        steps=(
            TurnStep(
                error=ErrorSpec(
                    status_code=429,
                    error_type="rate_limit_error",
                    message="Synthetic transient rate limit.",
                    retry_after="0",
                    extra_headers=(
                        ("anthropic-ratelimit-requests-remaining", "0"),
                        ("x-ratelimit-remaining-requests", "0"),
                    ),
                )
            ),
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="MEIVA_DISPLAY_TO_USER\nRecovered after transient 429.",
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "api_error_500_mid_session": Scenario(
        name="api_error_500_mid_session",
        description="Executes one tool call, then fails mid-session with HTTP 500 api_error.",
        prompt="Run echo before-500 then observe a mid-session 500 error.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="tool_use",
                        tool_id="toolu_synth_500",
                        tool_name="Bash",
                        tool_input={"command": "echo before-500"},
                    ),
                ),
                stop_reason="tool_use",
            ),
            TurnStep(
                error=ErrorSpec(
                    status_code=500,
                    error_type="api_error",
                    message="Synthetic internal server error mid-session.",
                )
            ),
        ),
    ),
    "api_error_502_mid_session": Scenario(
        name="api_error_502_mid_session",
        description="Executes one tool call, then fails mid-session with HTTP 502 bad gateway.",
        prompt="Run echo before-502 then observe a mid-session 502 error.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="tool_use",
                        tool_id="toolu_synth_502",
                        tool_name="Bash",
                        tool_input={"command": "echo before-502"},
                    ),
                ),
                stop_reason="tool_use",
            ),
            TurnStep(
                error=ErrorSpec(
                    status_code=502,
                    error_type="api_error",
                    message="Synthetic bad gateway mid-session.",
                )
            ),
        ),
    ),
    "api_error_529_overloaded": Scenario(
        name="api_error_529_overloaded",
        description="Executes one tool call, then fails mid-session with HTTP 529 overloaded.",
        prompt="Run echo before-529 then observe a mid-session 529 overload.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="tool_use",
                        tool_id="toolu_synth_529",
                        tool_name="Bash",
                        tool_input={"command": "echo before-529"},
                    ),
                ),
                stop_reason="tool_use",
            ),
            TurnStep(
                error=ErrorSpec(
                    status_code=529,
                    error_type="overloaded_error",
                    message="Synthetic overloaded error mid-session.",
                    retry_after="0",
                )
            ),
        ),
    ),
    "mid_stream_tcp_reset": Scenario(
        name="mid_stream_tcp_reset",
        description=(
            "Sends one SSE delta then drops the TCP socket before message_stop/"
            "response.completed, then succeeds on retry."
        ),
        prompt="Test mid-stream TCP reset recovery.",
        sse_chunk_size=10,
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="Partial delta before abrupt TCP disconnect.",
                    ),
                ),
                truncate_sse_after_deltas=1,
            ),
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="MEIVA_DISPLAY_TO_USER\nRecovered after mid-stream reset.",
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "context_compaction_resume": Scenario(
        name="context_compaction_resume",
        description="Returns a compaction summary step followed by resumed work.",
        prompt="Summarize prior context then continue the synthetic check.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="Compaction summary: prior synthetic check succeeded.",
                    ),
                ),
                stop_reason="end_turn",
            ),
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="MEIVA_DISPLAY_TO_USER\nResumed work after compaction.",
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "parallel_tool_error_recovery": Scenario(
        name="parallel_tool_error_recovery",
        description="Two parallel shell calls (one OK, one exit 1 error) followed by recovery.",
        prompt="Run echo alpha and false in parallel, then recover.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="thinking",
                        text="Running one succeeding and one failing tool call in parallel.",
                    ),
                    ContentBlock(
                        kind="tool_use",
                        tool_id="toolu_synth_ok",
                        tool_name="Bash",
                        tool_input={"command": "echo alpha"},
                    ),
                    ContentBlock(
                        kind="tool_use",
                        tool_id="toolu_synth_err",
                        tool_name="Bash",
                        tool_input={"command": "false"},
                    ),
                ),
                stop_reason="tool_use",
            ),
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="MEIVA_DISPLAY_TO_USER\nalpha succeeded and false error was handled.",
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "control_char_prompt": Scenario(
        name="control_char_prompt",
        description="PR #216: prompt containing raw C0 control bytes (BS and BEL).",
        prompt="Check control\x08\x08char\x07handling.",
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="MEIVA_DISPLAY_TO_USER\nControl-byte prompt handled.",
                    ),
                ),
                stop_reason="end_turn",
            ),
        ),
    ),
    "interleaved_sse_notifications": Scenario(
        name="interleaved_sse_notifications",
        description="PR #234: emits interleaved out-of-order notification frames mid-stream.",
        prompt="Observe interleaved server notifications during streaming.",
        sse_chunk_size=14,
        steps=(
            TurnStep(
                blocks=(
                    ContentBlock(
                        kind="text",
                        text="MEIVA_DISPLAY_TO_USER\nFinished despite interleaved notifications.",
                    ),
                ),
                stop_reason="end_turn",
                extra_sse_events=(
                    ("ping", {"type": "ping"}),
                    (
                        "notification",
                        {
                            "type": "notification",
                            "method": "account/rateLimits/updated",
                            "params": {"rateLimits": {"primary": {"usedPercent": 42}}},
                        },
                    ),
                ),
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
