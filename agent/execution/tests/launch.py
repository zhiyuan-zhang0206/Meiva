# meiva:note
# The launch block of a test exec request: a named node, no collector, and the agent's settings.

from __future__ import annotations

from agent.execution.protocol import ExecLaunch


def exec_launch(
    settings: dict[str, object] | None = None, *, otlp_endpoint: str | None = None
) -> ExecLaunch:
    return ExecLaunch(machine="test-node", otlp_endpoint=otlp_endpoint, settings=settings or {})
