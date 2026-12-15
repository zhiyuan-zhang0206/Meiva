from __future__ import annotations

from .model import AgentSteps

USER_MESSAGE_STEPS_REMINDER = (
    "Progress checklist: if this request involves multiple stages, call "
    '`meiva.ui.set_steps([{"title": ..., "status": ...}])` once you commit to the plan '
    "(3-8 concise phase titles; statuses: `pending`, `in_progress`, `done`, `blocked`, `skipped`). "
    "Update it only at stage transitions, replans, completion, or when pausing on an external wait "
    "(mark `blocked` with a short `blocked_reason`). Do not update it on every tool call."
)

FOCUS_STEER_REMINDER = (
    "The user is currently viewing your progress. If you are working on a multi-step task, "
    "call `meiva.ui.set_steps(...)` to sync your current high-level steps and status "
    "(use `blocked` with `blocked_reason` for any cross-turn wait)."
)

TURN_END_UNCLOSED_STEPS_REMINDER = (
    "Your progress checklist still has step(s) marked `in_progress` as this turn ends. "
    "Call `meiva.ui.set_steps(...)` to mark finished steps `done`, or mark paused work `blocked` "
    "with a concise `blocked_reason` stating what external event or decision you are waiting on."
)

STEPS_COMPACT_REMINDER = (
    "If you maintain a progress checklist via `meiva.ui.set_steps(...)`, make sure finished "
    "items are marked `done` and any `blocked` wait still applies."
)

_STATUS_MARKERS: dict[str, str] = {
    "done": "[x]",
    "in_progress": "[~]",
    "blocked": "[!]",
    "pending": "[ ]",
    "skipped": "[-]",
}


def steps_context_text(steps: AgentSteps) -> str:
    if not steps.steps:
        return ""
    lines = ["Current progress checklist (`meiva.ui.set_steps`):"]
    for step in steps.steps:
        marker = _STATUS_MARKERS.get(step.status, "[ ]")
        suffix = f" — waiting: {step.blocked_reason}" if step.blocked_reason else ""
        lines.append(f"- {marker} ({step.status}) {step.title}{suffix}")
    return "\n".join(lines)
