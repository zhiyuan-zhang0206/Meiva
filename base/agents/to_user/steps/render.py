from __future__ import annotations

from base.api_contracts.user_delivery import StepStatus

from .model import AgentSteps

USER_MESSAGE_STEPS_REMINDER = (
    "Progress checklist: if this request involves multiple stages, call "
    '`meiva.ui.set_steps([{"title": ..., "status": ...}])` once you commit to the plan '
    "(3-8 concise phase titles; statuses: `pending`, `in_progress`, `done`, `skipped`). "
    "Update it only at stage transitions, replans, completion, or when pausing on an external wait "
    "(describe the wait in the title). Do not update it on every tool call."
)


STEPS_COMPACT_REMINDER = (
    "If you maintain a progress checklist via `meiva.ui.set_steps(...)`, make sure finished "
    "items are marked `done` and titles still reflect any external waits."
)

_STATUS_MARKERS: dict[StepStatus, str] = {
    "done": "[x]",
    "in_progress": "[~]",
    "pending": "[ ]",
    "skipped": "[-]",
}


def steps_context_text(steps: AgentSteps) -> str:
    if not steps.steps:
        return ""
    lines = ["Current progress checklist (`meiva.ui.set_steps`):"]
    for step in steps.steps:
        marker = _STATUS_MARKERS[step.status]
        lines.append(f"- {marker} ({step.status}) {step.title}")
    return "\n".join(lines)
