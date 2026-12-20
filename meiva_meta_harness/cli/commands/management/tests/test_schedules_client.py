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

    def gateway(
        node_config: Path | None, node_connection: LocalHostConnection | None
    ) -> httpx.Client:
        assert node_config == Path("connection.json")
        assert node_connection is None
        return httpx.Client(base_url="http://node", transport=httpx.MockTransport(record))

    verb, *rest = argv
    args = argparse.Namespace(
        node_config=Path("connection.json"),
        node_connection=None,
        schedules_cmd=verb,
        key=rest[0] if rest else None,
        limit=50,
        lines=int(rest[2]) if rest[1:2] == ["--lines"] else 200,
    )
    return run_schedules(args, gateway), seen


def test_the_listing_prints_the_key_every_other_verb_takes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    snapshot = {
        "observed_at": "2026-12-16T00:00:00Z",
        "schedules": [
            _ENTRY,
            {
                **_ENTRY,
                "schedule_key": f"ubuntu:local_agent:{_AGENT}:8",
                "id": 8,
                "last_error": "exit status 1: Traceback\nModuleNotFoundError: No module named 'x'",
            },
        ],
        "unavailable_hosts": ["mac"],
        "unavailable_scopes": [
            {
                "host": "air",
                "scope": "local_agent",
                "scope_agent": "019b0000-0000-7000-8000-000000000001",
                "agent_id": 405,
                "reason": "legacy schedules not imported: bad trigger",
            }
        ],
    }
    rc, seen = _run(["ls"], lambda _r: httpx.Response(200, json=snapshot))
    assert rc == 0
    assert [(r.method, r.url.path, r.url.query) for r in seen] == [("GET", "/api/schedules", b"")]
    out, err = capsys.readouterr()
    rows = [line.split("\t") for line in out.splitlines()[1:3]]
    assert [(row[0], row[-1]) for row in rows] == [
        (_ENTRY["schedule_key"], "-"),
        (f"ubuntu:local_agent:{_AGENT}:8", "ModuleNotFoundError: No module named 'x'"),
    ]
    assert "unreachable: mac" in err
    assert "air an agent not listed: legacy schedules not imported: bad trigger" in err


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


def test_reads_carry_the_target_and_their_window_as_query_parameters(
    capsys: pytest.CaptureFixture[str],
) -> None:
    logs = {"source": "latest", "lines": ["one", "two"]}
    rc, seen = _run(
        ["logs", "mac:machine::3", "--lines", "5"],
        lambda _r: httpx.Response(200, json=logs),
    )
    assert rc == 0
    assert seen[0].url.path == "/api/schedules/logs"
    assert dict(seen[0].url.params) == {"host": "mac", "scope": "machine", "id": "3", "lines": "5"}
    assert capsys.readouterr().out.splitlines() == ["source: latest", "one", "two"]


def test_a_refusal_prints_the_gateway_reason(capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(
        ["delete", "mac:machine::3"],
        lambda _r: httpx.Response(409, json={"detail": "Only external schedules can be deleted"}),
    )
    assert rc == 1
    assert "HTTP 409 (Only external schedules can be deleted)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "key", ["mac:machine:3", "mac:weekly::3", "mac:machine::x", "mac:local_agent::3"]
)
def test_a_malformed_key_sends_nothing(capsys: pytest.CaptureFixture[str], key: str) -> None:
    rc, seen = _run(["get", key], lambda _r: httpx.Response(500))
    assert rc == 1
    assert seen == []
    assert capsys.readouterr().err.startswith("meiva schedules: ")


def _raise(error: httpx.TransportError) -> _Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        raise type(error)(str(error), request=request)

    return handle


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (httpx.ReadTimeout("slow"), "did not answer in time (10 s)"),
        (httpx.ConnectError("refused"), "Node gateway is unreachable"),
    ],
)
def test_a_timeout_is_told_apart_from_an_unreachable_gateway(
    capsys: pytest.CaptureFixture[str], error: httpx.TransportError, said: str
) -> None:
    rc, _ = _run(["ls"], _raise(error))
    assert rc == 1
    assert said in capsys.readouterr().err
