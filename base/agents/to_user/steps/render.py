from __future__ import annotations

from base.api_contracts.conversation.chat.user_delivery import StepStatus

from .model import AgentSteps

USER_MESSAGE_STEPS_REMINDER = (
    "Steps: if this request involves multiple stages, call "
    '`meiva.ui.set_steps([{"title": ..., "status": ...}], goal="...")` once you commit to '
    "the plan (a concise goal sentence saying what the steps accomplish; 3-8 concise phase "
    "titles; statuses: `pending`, `in_progress`, `paused`, `done`, `skipped`). "
    "Mark a step `paused`, not `in_progress`, while it waits for a person or an external result, "
    "and say what it waits for in the title. "
    "Update it only at stage transitions, replans, completion, or waits. "
    "Do not update it on every tool call."
)


STEPS_COMPACT_REMINDER = (
    "If you maintain steps via `meiva.ui.set_steps(...)`, make sure the goal "
    "still describes the work, finished items are marked `done`, waiting items are marked "
    "`paused`, and their titles say what they wait for."
)

_STATUS_MARKERS: dict[StepStatus, str] = {
    "done": "[x]",
    "in_progress": "[~]",
    "paused": "[=]",
    "pending": "[ ]",
    "skipped": "[-]",
}


def steps_context_text(steps: AgentSteps) -> str:
    if not steps.steps:
        return ""
    lines = [f"Current steps goal (`meiva.ui.set_steps`): {steps.goal}"]
    for step in steps.steps:
        marker = _STATUS_MARKERS[step.status]
        lines.append(f"- {marker} ({step.status}) {step.title}")
    return "\n".join(lines)
