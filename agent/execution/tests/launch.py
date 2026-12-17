# meiva:note
# The launch block of a test exec request: a named node, no collector, and the agent's settings.

from __future__ import annotations

from agent.execution.protocol import ExecLaunch

# meiva:note
# The settings a parent delivers for an agent that pins nothing: every name `child_settings` sends.
EXEC_TEST_SETTINGS: dict[str, object] = {
    "llm_model": "test-model",
    "sdk_disable": [],
    "eval_isolation": False,
    "eval_network_allowlist": [],
    "exec_output_max_chars": 30_000,
    "message_timestamps": True,
    "llm_stream_ttft_timeout_seconds": None,
    "llm_stream_total_timeout_seconds": None,
    "llm_stream_inter_chunk_timeout_seconds": None,
    "reasoning_effort": None,
    "claude_thinking_budget_tokens": None,
    "auto_compact_fraction": None,
    "auto_compact_ceiling_tokens": None,
    "compact_reminder_fraction": None,
}


def exec_launch(
    settings: dict[str, object] | None = None, *, otlp_endpoint: str | None = None
) -> ExecLaunch:
    return ExecLaunch(
        machine="test-node",
        otlp_endpoint=otlp_endpoint,
        settings={**EXEC_TEST_SETTINGS, **(settings or {})},
    )
