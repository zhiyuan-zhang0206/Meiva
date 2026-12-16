from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from meiva.sdk_surface import process_context
from meiva.tests.fixtures.gateway_wire import (
    GatewayStub,
    GatewayWire,
    Reply,
)
from meiva.tests.fixtures.gateway_wire import (
    gateway_stub as gateway_stub,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SNIPPET_PATH = "meiva_builtins/skills/coordination/meiva-goal/scripts/watch_idle.py"


def _load_snippet() -> ModuleType:
    spec = importlib.util.spec_from_file_location("goal_watch_idle", _REPO_ROOT / _SNIPPET_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def watcher_wire(gateway_stub: GatewayStub) -> Iterator[GatewayStub]:
    previous = process_context.bound_context()
    with GatewayWire.open(gateway_stub, agent_id=7, retries=1) as opened:
        process_context.bind_context(opened.context)
        try:
            yield gateway_stub
        finally:
            if previous is None:
                process_context.unbind_context()
            else:
                process_context.bind_context(previous)


def test_an_already_idle_target_wakes_on_the_first_read(watcher_wire: GatewayStub) -> None:
    module = _load_snippet()
    watcher_wire.reply("GET", "/api/agents/42", {"status": "idling"})
    watcher_wire.reply("POST", "/api/agents/7/messages", {"status": "accepted"})
    vars(module)["watch"](42, interval_s=0)
    assert [(r.method, r.path) for r in watcher_wire.received] == [
        ("GET", "/api/agents/42"),
        ("POST", "/api/agents/7/messages"),
    ]


def test_watch_reads_status_until_idle_through_a_gateway_restart(
    watcher_wire: GatewayStub,
) -> None:
    module = _load_snippet()
    watcher_wire.reply_in_turn(
        "GET",
        "/api/agents/42",
        [
            Reply(503, {"detail": "gateway restarting"}),
            Reply(200, {"status": "running"}),
            Reply(200, {"status": "idling"}),
        ],
    )
    watcher_wire.reply("POST", "/api/agents/7/messages", {"status": "accepted"})
    vars(module)["watch"](42, interval_s=0)
    assert [(r.method, r.path) for r in watcher_wire.received] == [
        ("GET", "/api/agents/42"),
        ("GET", "/api/agents/42"),
        ("GET", "/api/agents/42"),
        ("POST", "/api/agents/7/messages"),
    ]
    assert "target an agent idled" in watcher_wire.received[-1].body["content"]
