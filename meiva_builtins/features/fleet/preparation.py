from __future__ import annotations

from base.api_contracts.harness.model.operations import ModelFacts
from base.host.env.agent_slices import AgentSlices


def fleet_self_section(_slices: AgentSlices, *, catalog: ModelFacts) -> str:
    del catalog
    return (
        "## Fleet\n\n"
        "Use `meiva-workflow` to choose how to work. Load `meiva-fleet` for coordination "
        "and use `meiva.ui.ask` for user decisions.\n\n"
        "## Agent-to-agent communication\n\n"
        "Send assignments and progress directly to whoever must act with "
        "`meiva.agents.send_message`. Message another agent only when they must reply, "
        "decide, act, or know something to continue. Say what happened, what you need, "
        "and what breaks without it. Use one reporter per milestone. "
        "Act on received messages without courtesy ACKs. Follow explicit reporting agreements. "
        "When your work is complete, send the result to the agent who delegated it and end the turn."
    )


def fleet_compact_reminder(_slices: AgentSlices, *, catalog: ModelFacts) -> str:
    del catalog
    return (
        "If you are coordinating work, reconcile changed work status and record "
        "outstanding assignments, promised reports, blockers and artifact locations "
        "in your durable working notes. Keep any user-facing commitments current "
        "in the shared to-user document. Update existing records only when something "
        "changed; compaction alone is not a reason to send peers or the user a message."
    )
