from contextlib import suppress
from pathlib import Path

from base.api_contracts.harness.model.operations import ModelFacts
from base.host.env.agent_slices import AgentSlices

TO_DO_BETTER_FILENAME = "to_do_better.md"

REMINDER = (
    "If this context window produced a lesson worth keeping — a mistake you made, a wrong "
    "assumption, or a correction from the user — append it to your workspace's "
    f"`{TO_DO_BETTER_FILENAME}`: what went wrong and the specific change to make next time. "
    "Skip it when nothing qualifies; do not restate status, results, or the summary."
)


# meiva:link meiva_builtins/features/self_evolution/README.md
def self_evolution_compact_reminder(slices: AgentSlices, *, catalog: ModelFacts) -> str:
    del catalog
    if not slices.read("agent", "workspace_in_system_prompt"):
        return ""
    return REMINDER


def ensure_to_do_better(workspace: Path) -> None:
    path = workspace / TO_DO_BETTER_FILENAME
    with suppress(FileExistsError), path.open("x"):
        pass
