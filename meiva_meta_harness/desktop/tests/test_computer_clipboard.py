from __future__ import annotations

import json
from typing import Any, cast

import pytest

from base.log.tests.log_records import loguru_records as loguru_records
from meiva.support.context.tests.agents import agent_uuid

from ..computer.input import CLIPBOARD_MAX_CHARS
from .test_computer_input import Desktop
from .test_computer_input import desktop as desktop

MARKER = "do-not-leak-this-text"


def _result(response: Any) -> dict[str, Any]:
    assert response["ok"] is True, response
    return json.loads(cast(dict[str, Any], response["result"])["content"][0]["text"])


def _requests(desktop: Desktop, method: str) -> list[dict[str, Any]]:
    return [req for req in desktop.requests if req["method"] == method]


def _action(desktop: Desktop) -> Any:
    return next(event for event in desktop.events if event.event_name == "computer_action")


async def test_write_sends_text_and_reports_only_a_length(desktop: Desktop) -> None:
    response = await desktop.call("clipboard_write", {"text": MARKER, "task_id": 42})
    assert _result(response) == {"written": len(MARKER)}
    assert _requests(desktop, "clipboard_write") == [
        {"id": 1, "method": "clipboard_write", "text": MARKER}
    ]
    assert desktop.clipboard == MARKER
    assert desktop.daemon._state.screen.holder == agent_uuid(7)
    assert _action(desktop).attributes["task_id"] == 42


async def test_read_returns_text_types_and_length(desktop: Desktop) -> None:
    desktop.clipboard = "héllo \u4e16\u754c"
    result = _result(await desktop.call("clipboard_read", {}))
    assert result == {
        "text": "héllo \u4e16\u754c",
        "types": ["public.utf8-plain-text"],
        "length": 8,
        "truncated": False,
    }
    assert _requests(desktop, "clipboard_read") == [{"id": 1, "method": "clipboard_read"}]


async def test_audit_records_a_length_never_the_text(
    desktop: Desktop, loguru_records: list[dict[str, Any]]
) -> None:
    await desktop.call("clipboard_write", {"text": MARKER, "task_id": 42})
    await desktop.call("clipboard_read", {"task_id": 42})
    actions = [event for event in desktop.events if event.event_name == "computer_action"]
    assert [a.attributes["action"] for a in actions] == ["clipboard_write", "clipboard_read"]
    assert [a.attributes["coords"] for a in actions] == [f"{len(MARKER)} chars"] * 2
    assert all(a.attributes["outcome"] == "ok" for a in actions)
    assert MARKER not in repr([event.attributes for event in desktop.events])
    assert MARKER not in repr(loguru_records)


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"text": 123},
        {"text": None},
        {"text": ["x"]},
        {"text": "x", "password": MARKER},
        {"text": MARKER + "a" * CLIPBOARD_MAX_CHARS},
    ],
)
async def test_write_rejects_bad_input_before_the_helper_and_never_echoes_it(
    desktop: Desktop, args: dict[str, Any], loguru_records: list[dict[str, Any]]
) -> None:
    response = await desktop.call("clipboard_write", args)
    assert response["ok"] is False
    assert MARKER not in response["error"]
    assert not any(req["method"].startswith("clipboard") for req in desktop.requests)
    assert desktop.clipboard is None
    assert MARKER not in repr([event.attributes for event in desktop.events])
    assert MARKER not in repr(loguru_records)


@pytest.mark.parametrize(
    "tool,args", [("clipboard_read", {}), ("clipboard_write", {"text": MARKER})]
)
async def test_old_helper_fails_explicitly_without_touching_the_clipboard(
    desktop: Desktop, tool: str, args: dict[str, Any]
) -> None:
    desktop.clipboard_capable = False
    response = await desktop.call(tool, args)
    assert response["ok"] is False and "clipboard_v1" in response["error"]
    assert MARKER not in response["error"]
    assert not any(req["method"].startswith("clipboard") for req in desktop.requests)
    assert desktop.clipboard is None
    assert _action(desktop).attributes["outcome"] == "error"
