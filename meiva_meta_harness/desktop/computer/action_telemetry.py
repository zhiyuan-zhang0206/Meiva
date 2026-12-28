"""Structured telemetry for computer actions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from uuid import UUID

from base import telemetry
from base.log import logger
from meiva_meta_harness.host.permissions_helper.client import PermissionsHelperError

from .errors import ComputerUseError
from .input import background_window
from .screen import DesktopHelper, app_name
from .targets import WindowTarget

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


def _window_of(tool: str, args: dict[str, object]) -> WindowTarget | None:
    try:
        return background_window(tool, args)
    except ComputerUseError:
        return None  # The call was refused for a window it did not name properly.


def _app_acted_on(helper: DesktopHelper, window: WindowTarget | None) -> str | None:
    """Background input goes to its window's app, and every other action to the app in front."""
    with suppress(PermissionsHelperError, OSError):
        if window is not None:
            return app_name(helper, window.pid)
        return helper.frontmost_app()["app"] or None
    return None


def emit_computer_action(
    agent_id: UUID | None,
    tool: str,
    args: dict[str, object],
    outcome: str,
    error: str | None,
    result: dict[str, object] | None = None,
    *,
    helper: DesktopHelper | None = None,
    source_host: str | None = None,
) -> None:
    if agent_id is None:
        return
    window = _window_of(tool, args)
    attributes: dict[str, object] = {
        "action": tool,
        "app": None if helper is None else _app_acted_on(helper, window),
        "outcome": outcome,
        "error": error,
        "coords": audit_coords(tool, args, result),
        "path": result.get("path") if tool == "snapshot" and result else None,
        "task_id": args.get("task_id"),
    }
    if window is not None:
        attributes["target"] = {"pid": window.pid, "window_id": window.window_id}
    if source_host is not None:
        attributes["source_host"] = source_host
    try:
        telemetry.emit(
            "audit",
            "computer_action",
            agent_id=agent_id,
            source=f"agent:{agent_id}",
            attributes=attributes,
        )
    except Exception as exc:
        logger.warning("[computer-mcp] non-blocking telemetry emit failed: {}", exc)
