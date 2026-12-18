"""Task-session tracking for the computer-use daemon's audit stream (Phase 2).

`computer_action` rows already carry the caller's task_id (a caller-side
handle, not a daemon notion). This module adds the session envelope around
them: the first action of a task_id emits a `computer_session_start` event
and an idle task — no action for SESSION_IDLE_S, default 10 minutes — emits a
`computer_session_end` event on the next `note()`.

The sweep is lazy (no background task): endings are only noticed while the
daemon is doing something. A task that goes idle forever never emits `end` —
its start + actions remain complete facts for replay, so this is fine.

The idle window is `config.COMPUTER_USE_CONFIG.computer_use_session_idle_s` (600s).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime

DEFAULT_IDLE_S = 600.0

SessionEvent = tuple[str, int, dict[str, object]]


class _TaskSession:
    __slots__ = ("action_count", "agent_id", "first_action_at", "first_tool", "last_action_at")

    def __init__(self, agent_id: int, now: float, tool: str) -> None:
        self.agent_id = agent_id
        self.first_tool = tool
        self.first_action_at = now
        self.last_action_at = now
        self.action_count = 1


class TaskSessionTracker:
    """Lazy task-session envelope: start on first action, end after idle."""

    def __init__(self, idle_s: float = DEFAULT_IDLE_S) -> None:
        self._idle_s = idle_s
        self._sessions: dict[int, _TaskSession] = {}

    def note(self, task_id: int, agent_id: int, tool: str, *, now: float) -> list[SessionEvent]:
        events = self._sweep(now)
        sess = self._sessions.get(task_id)
        if sess is None:
            sess = _TaskSession(agent_id, now, tool)
            self._sessions[task_id] = sess
            events.append(
                (
                    "computer_session_start",
                    agent_id,
                    {
                        "task_id": task_id,
                        "first_tool": tool,
                        "first_action_at": _iso(now),
                    },
                )
            )
            return events
        sess.last_action_at = now
        sess.action_count += 1
        return events

    def _sweep(self, now: float) -> list[SessionEvent]:
        expired = [
            task_id
            for task_id, sess in self._sessions.items()
            if now - sess.last_action_at > self._idle_s
        ]
        events: list[SessionEvent] = []
        for task_id in expired:
            sess = self._sessions.pop(task_id)
            events.append(
                (
                    "computer_session_end",
                    sess.agent_id,
                    {
                        "task_id": task_id,
                        "action_count": sess.action_count,
                        "first_action_at": _iso(sess.first_action_at),
                        "last_action_at": _iso(sess.last_action_at),
                        "outcome": "idle_timeout",
                    },
                )
            )
        return events


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


_AuditArgs = Mapping[str, object]
_AuditResult = Mapping[str, object] | None


def _coords_point(args: _AuditArgs, result: _AuditResult) -> str | None:
    del result
    return f"{args['x']},{args.get('y')}" if "x" in args else None


def _coords_drag(args: _AuditArgs, result: _AuditResult) -> str | None:
    del result
    return f"{args.get('start_x')},{args.get('start_y')}->{args.get('end_x')},{args.get('end_y')}"


def _coords_click_text(args: _AuditArgs, result: _AuditResult) -> str | None:
    del args
    return None if result is None else f"{result.get('x')},{result.get('y')}"


def _coords_ax_act(args: _AuditArgs, result: _AuditResult) -> str | None:
    del args
    if result is None:
        return None
    return (
        f"{result.get('x')},{result.get('y')},{result.get('native_action', result.get('action'))}"
    )


def _coords_mouse_button(args: _AuditArgs, result: _AuditResult) -> str | None:
    del result
    where = f"{args['x']},{args.get('y')}" if "x" in args else "pointer"
    return f"{where},{args.get('button', 'left')}"


def _coords_scroll(args: _AuditArgs, result: _AuditResult) -> str | None:
    del result
    return f"{args.get('x')},{args.get('y')},{args.get('dy')}"


def _coords_key(args: _AuditArgs, result: _AuditResult) -> str | None:
    del result
    return str(args.get("key") or args.get("keycode") or "")


def _coords_clipboard_write(args: _AuditArgs, result: _AuditResult) -> str | None:
    del args
    return None if result is None else f"{result.get('written')} chars"


def _coords_clipboard_read(args: _AuditArgs, result: _AuditResult) -> str | None:
    del args
    if result is None:
        return None
    return f"{result['length']} chars" if result.get("text") is not None else "no text"


_AUDIT_COORDS: dict[str, Callable[[_AuditArgs, _AuditResult], str | None]] = {
    "click": _coords_point,
    "move": _coords_point,
    "drag": _coords_drag,
    "click_text": _coords_click_text,
    "ax_act": _coords_ax_act,
    "scroll": _coords_scroll,
    "mouse_down": _coords_mouse_button,
    "mouse_up": _coords_mouse_button,
    "key": _coords_key,
    "clipboard_write": _coords_clipboard_write,
    "clipboard_read": _coords_clipboard_read,
}


def audit_coords(tool: str, args: _AuditArgs, result: _AuditResult) -> str | None:
    describe = _AUDIT_COORDS.get(tool)
    return None if describe is None else describe(args, result)
