from __future__ import annotations

from base.api_contracts.agent_contract import Harness
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.lm.harness.handoff import EntryPoint, HarnessContribution

FLEET_HANDOFF = HarnessContribution(
    harnesses=frozenset({Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY}),
    entries=(
        EntryPoint(
            "meiva.ui",
            "deliver through the configured user delivery protocol",
        ),
    ),
    overlaps=(
        "When you need the user to answer or decide, ask with `meiva.ui.ask` (see "
        "`meiva.help(meiva.ui)`) in preference to your CLI's own ask-user or question tool. "
        "Meiva shows the question to the user in Meiva, keeps it open until they answer and "
        "hands the answer back to you, while a question raised inside the CLI session is never "
        "seen by them.",
    ),
    discipline=(
        "Send assignments and progress with `meiva.agents.send_message`. When your work "
        "is complete, send the result to your delegator and end the turn.",
    ),
)


def fleet_self_section(_slices: AgentSlices, *, catalog: ModelCatalog) -> str:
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


def fleet_compact_reminder(_slices: AgentSlices, *, catalog: ModelCatalog) -> str:
    del catalog
    return (
        "If you are coordinating work, reconcile changed work status and record "
        "outstanding assignments, promised reports, blockers and artifact locations "
        "in your durable working notes. Keep any user-facing commitments current "
        "in the shared to-user document. Update existing records only when something "
        "changed; compaction alone is not a reason to send peers or the user a message."
    )
