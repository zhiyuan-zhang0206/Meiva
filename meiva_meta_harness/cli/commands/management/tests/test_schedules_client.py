from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from meiva_meta_harness.browser_http.contracts.schedules import HostSchedulesSnapshot
from meiva_meta_harness.cli.commands.agents.node_client import LocalHostConnection
from meiva_meta_harness.cli.commands.management.schedules import run_schedules

_AGENT = UUID("0190a000-0000-7000-8000-00000000f00d")
_AGENT_NO_ALIAS = UUID("0190a000-0000-7000-8000-00000000cafe")
_ENTRY = {
    "schedule_key": f"ubuntu:local_agent:{_AGENT}:7",
    "host": "ubuntu",
    "scope": "local_agent",
    "scope_agent": str(_AGENT),
    "scope_alias": 42,
    "id": 7,
    "name": "nightly",
    "description": "Nightly check",
    "enabled": True,
    "status": "scheduled",
    "action": "message",
    "trigger_kind": "cron",
    "cron_expr": "0 3 * * *",
    "timezone": "UTC",
    "timeout_seconds": 600,
}
_SYSTEM_ENTRY = {
    "schedule_key": "ubuntu:machine::1",
    "host": "ubuntu",
    "scope": "machine",
    "scope_agent": None,
    "id": 1,
    "name": "cleanup",
    "enabled": True,
    "status": "scheduled",
    "action": "script",
    "trigger_kind": "every",
    "interval_seconds": 300,
    "timezone": "UTC",
    "timeout_seconds": 60,
}
_UNALIASED_AGENT_ENTRY = {
    **_ENTRY,
    "schedule_key": f"ubuntu:local_agent:{_AGENT_NO_ALIAS}:8",
    "scope_agent": str(_AGENT_NO_ALIAS),
    "scope_alias": None,
    "id": 8,
    "name": "watcher",
}
_COMPLETED_ENTRY = {
    **_SYSTEM_ENTRY,
    "schedule_key": "ubuntu:machine::9",
    "id": 9,
    "name": "done-once",
    "enabled": False,
    "status": "completed",
}
_CANCELLED_ENTRY = {
    **_SYSTEM_ENTRY,
    "schedule_key": "ubuntu:machine::10",
    "id": 10,
    "name": "dropped-once",
    "enabled": False,
    "status": "cancelled",
}
_SNAPSHOT = {
    "observed_at": "2026-12-26T18:00:00Z",
    "schedules": [
        _SYSTEM_ENTRY,
        _ENTRY,
        _UNALIASED_AGENT_ENTRY,
        _COMPLETED_ENTRY,
        _CANCELLED_ENTRY,
    ],
    "unavailable_hosts": ["peer-a"],
    "unavailable_scopes": [
        {
            "host": "ubuntu",
            "scope": "local_agent",
            "scope_agent": str(_AGENT),
            "agent_id": 42,
            "reason": "unreadable",
        }
    ],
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
    positional = [token for token in rest if not token.startswith("--")]
    args = argparse.Namespace(
        node_connection=connection,
        schedules_cmd=verb,
        key=positional[0] if positional else None,
        all="--all" in rest,
        json="--json" in rest,
        limit=50,
        lines=int(rest[rest.index("--lines") + 1]) if "--lines" in rest else 200,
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


def test_ls_shows_owner_and_trigger_and_filters_terminal_statuses_by_default(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, _ = _run(["ls"], lambda _r: httpx.Response(200, json=_SNAPSHOT))
    assert rc == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[0] == "key\towner\tname\ttrigger\tenabled\tstatus\tnext\tlast_error"
    assert lines[1].startswith("ubuntu:machine::1\tsystem\tcleanup\tevery 300s (UTC)\t")
    assert lines[2].startswith(
        f"ubuntu:local_agent:{_AGENT}:7\t#42\tnightly\tcron 0 3 * * * (UTC)\t"
    )
    assert lines[3].startswith(
        f"ubuntu:local_agent:{_AGENT_NO_ALIAS}:8\t0000cafe\twatcher\tcron 0 3 * * * (UTC)\t"
    )
    assert len(lines) == 4
    assert "peer-a" in captured.err
    assert "unreadable" in captured.err

    rc_all, _ = _run(["ls", "--all"], lambda _r: httpx.Response(200, json=_SNAPSHOT))
    assert rc_all == 0
    all_out = capsys.readouterr().out.splitlines()
    assert len(all_out) == 6
    assert any("done-once" in line for line in all_out)
    assert any("dropped-once" in line for line in all_out)


def test_ls_json_respects_all_and_reports_unavailable(capsys: pytest.CaptureFixture[str]) -> None:
    rc, _ = _run(["ls", "--json"], lambda _r: httpx.Response(200, json=_SNAPSHOT))
    assert rc == 0
    captured = capsys.readouterr()
    snapshot = HostSchedulesSnapshot.model_validate_json(captured.out)
    assert [row.name for row in snapshot.schedules] == ["cleanup", "nightly", "watcher"]
    assert snapshot.schedules[1].scope_alias == 42
    assert snapshot.schedules[1].description == "Nightly check"
    assert snapshot.schedules[1].action == "message"
    assert snapshot.unavailable_hosts == ("peer-a",)
    assert "peer-a" in captured.err

    rc_all, _ = _run(["ls", "--all", "--json"], lambda _r: httpx.Response(200, json=_SNAPSHOT))
    assert rc_all == 0
    all_snapshot = HostSchedulesSnapshot.model_validate_json(capsys.readouterr().out)
    assert len(all_snapshot.schedules) == 5


def test_get_runs_and_logs_support_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    key = str(_ENTRY["schedule_key"])
    rc_get, _ = _run(["get", key, "--json"], lambda _r: httpx.Response(200, json=_ENTRY))
    assert rc_get == 0
    assert json.loads(capsys.readouterr().out)["description"] == "Nightly check"

    runs_body = [{"id": 1, "ran_at": "2026-12-26T18:00:00Z", "ok": True, "note": "done"}]
    rc_runs, _ = _run(["runs", key, "--json"], lambda _r: httpx.Response(200, json=runs_body))
    assert rc_runs == 0
    assert json.loads(capsys.readouterr().out)[0]["note"] == "done"

    logs_body = {"source": "latest", "lines": ["line 1", "line 2"]}
    rc_logs, _ = _run(["logs", key, "--json"], lambda _r: httpx.Response(200, json=logs_body))
    assert rc_logs == 0
    assert json.loads(capsys.readouterr().out) == logs_body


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
