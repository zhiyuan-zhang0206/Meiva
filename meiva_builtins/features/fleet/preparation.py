from __future__ import annotations

from base.api_contracts.harness.model.operations import ModelFacts
from base.host.env.agent_slices import AgentSlices


def fleet_self_section(_slices: AgentSlices, *, catalog: ModelFacts) -> str:
    del catalog
    return (
        "# Working with other agents\n\n"
        "Load `meiva-fleet` before you delegate or coordinate work. Follow its peer reporting "
        "contract. Send assignments and qualifying reports directly to whoever must act with "
        "`meiva.agents.send_message`. Say what happened, what you need, and what breaks without it. "
        "End the turn after delivering the agreed result."
    )


def fleet_compact_reminder(_slices: AgentSlices, *, catalog: ModelFacts) -> str:
    del catalog
    return (
        "If you are coordinating work, record outstanding assignments, promised reports, "
        "blockers and artifact locations in your personal memory. Update existing records only "
        "when something changed; compaction alone is not a reason to message peers or the user."
    )
