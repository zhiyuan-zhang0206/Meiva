"""What the New Agent form offers: one usable machine, one that does not answer."""

from __future__ import annotations

from base.api_contracts.host.agents.create_agent import (
    CreateAgentHarnessOption,
    CreateAgentMachineRow,
    CreateAgentModelOption,
    CreateAgentOptionsSnapshot,
)
from base.api_contracts.runtime.agent.agent_contract import Harness

from .mock_state import NODE_ID

OFFLINE_NODE = "offline-box"

NEW_AGENT_OPTIONS = CreateAgentOptionsSnapshot(
    machines=(
        CreateAgentMachineRow(
            node=NODE_ID,
            local=True,
            state="responding",
            harnesses=(
                CreateAgentHarnessOption(
                    harness=Harness.CODEX,
                    launchable=True,
                    models=(
                        CreateAgentModelOption(
                            id="gpt-5.4",
                            reasoning_effort_options=("low", "high"),
                            reasoning_effort_default="high",
                        ),
                    ),
                ),
                CreateAgentHarnessOption(
                    harness=Harness.CLAUDE_CODE,
                    launchable=True,
                    models=(
                        CreateAgentModelOption(
                            id="claude-sonnet-4-6",
                            reasoning_effort_options=("low", "medium", "high"),
                            reasoning_effort_default="medium",
                        ),
                        CreateAgentModelOption(id="claude-haiku-4-5"),
                    ),
                ),
                CreateAgentHarnessOption(
                    harness=Harness.ANTIGRAVITY, launchable=False, reason="Not signed in"
                ),
            ),
        ),
        CreateAgentMachineRow(
            node=OFFLINE_NODE, local=False, state="unavailable", error="Host is unreachable"
        ),
    ),
    unavailable_hosts=(OFFLINE_NODE,),
)
