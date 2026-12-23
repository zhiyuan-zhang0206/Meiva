from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from meiva_meta_harness.cli.commands.agents.node_client import LocalHostConnection
from meiva_meta_harness.cli.commands.management.schedules import run_schedules

_AGENT = UUID("0190a000-0000-7000-8000-00000000f00d")
_ENTRY = {
    "schedule_key": f"ubuntu:local_agent:{_AGENT}:7",
    "host": "ubuntu",
    "scope": "local_agent",
    "scope_agent": str(_AGENT),
    "id": 7,
    "name": "nightly",
    "enabled": True,
    "status": "scheduled",
    "action": "message",
    "trigger_kind": "cron",
    "cron_expr": "0 3 * * *",
    "timezone": "UTC",
    "timeout_seconds": 600,
}

type _Handler = Callable[[httpx.Request], httpx.Response]


def _run(argv: list[str], handler: _Handler) -> tuple[int, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    connection = LocalHostConnection(Path("meiva.token"), 8280)

    def gateway(node_connection: LocalHostConnection) -> httpx.Client:
        assert node_connection == connection
        return httpx.Client(base_url="http://node", transport=httpx.MockTransport(record))

    verb, *rest = argv
    args = argparse.Namespace(
        node_connection=connection,
        schedules_cmd=verb,
        key=rest[0] if rest else None,
        limit=50,
        lines=int(rest[2]) if rest[1:2] == ["--lines"] else 200,
    )
    return run_schedules(args, gateway), seen


def test_a_key_round_trips_into_the_gateway_target(capsys: pytest.CaptureFixture[str]) -> None:
    rc, seen = _run(
        ["stop", str(_ENTRY["schedule_key"])],
        lambda _r: httpx.Response(200, json=_ENTRY),
    )
    assert rc == 0
    assert seen[0].method == "POST" and seen[0].url.path == "/api/schedules/stop"
    assert json.loads(seen[0].content) == {
        "host": "ubuntu",
        "scope": "local_agent",
        "id": 7,
        "scope_agent": str(_AGENT),
    }
    assert "key:         " + str(_ENTRY["schedule_key"]) in capsys.readouterr().out


def test_a_refusal_prints_the_gateway_reason(capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(
        ["delete", "mac:machine::3"],
        lambda _r: httpx.Response(409, json={"detail": "Only external schedules can be deleted"}),
    )
    assert rc == 1
    assert "HTTP 409 (Only external schedules can be deleted)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "key",
    [
        "mac:machine:3",
        "mac:machine::x",
    ],
)
def test_a_malformed_key_sends_nothing(capsys: pytest.CaptureFixture[str], key: str) -> None:
    rc, seen = _run(["get", key], lambda _r: httpx.Response(500))
    assert rc == 1
    assert seen == []
    assert capsys.readouterr().err.startswith("meiva schedules: ")
