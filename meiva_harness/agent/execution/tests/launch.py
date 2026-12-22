# meiva:note
# The launch block of a test exec request: a named node, no collector, and the agent's settings.

from __future__ import annotations

import sys
from pathlib import Path

from base.paths import harness_root
from meiva_harness.agent.execution.protocol import ExecLaunch

# meiva:note
# The settings a parent delivers for an agent that pins nothing: every name `child_settings` sends.
EXEC_TEST_SETTINGS: dict[str, object] = {
    "llm_model": "test-model",
    "sdk_disable": [],
    "context_file_max_chars": 30_000,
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


def install_harness_entrypoint(home: Path) -> None:
    """Expose the test environment's real Harness CLI through the installed layout."""
    command = harness_root(home) / "current" / "bin" / "meiva-harness"
    command.parent.mkdir(parents=True)
    command.symlink_to(Path(sys.executable).with_name(command.name))


def exec_launch(settings: dict[str, object] | None = None) -> ExecLaunch:
    return ExecLaunch(machine="test-node", settings={**EXEC_TEST_SETTINGS, **(settings or {})})
