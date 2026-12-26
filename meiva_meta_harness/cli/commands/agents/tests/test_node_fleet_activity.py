from __future__ import annotations

import argparse
import json
from dataclasses import dataclass

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.boundary.options import options
from meiva_meta_harness.cli.commands.agents.node_client import (
    FleetActivityOptions,
    print_fleet_activity,
)
from meiva_meta_harness.cli.commands.agents.parsers import add_agents_parser

_OBJECT = TypeAdapter(dict[str, object])


@dataclass(frozen=True)
class _ParsedFleetActivity(FleetActivityOptions):
    agents_cmd: str = ""


def test_fleet_activity_parser_accepts_flags() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    add_agents_parser(sub)

    args = parser.parse_args(
        [
            "agents",
            "fleet-activity",
            "--since",
            "2026-12-26T01:00:00Z",
            "--since-host",
            "node-a=2026-12-26T02:00:00Z",
            "--exclude-agent",
            "0198c1a0-0000-7000-8000-000000000301",
            "--no-messages",
            "--limit-per-host",
            "50",
            "--top-agents",
            "5",
            "--failed-turns",
            "3",
            "--json",
        ]
    )
    parsed = options(args, _ParsedFleetActivity)
    assert parsed.agents_cmd == "fleet-activity"
    assert parsed.since == "2026-12-26T01:00:00Z"
    assert parsed.since_host == ["node-a=2026-12-26T02:00:00Z"]
    assert parsed.exclude_agent == ["0198c1a0-0000-7000-8000-000000000301"]
    assert parsed.no_messages is True
    assert parsed.limit_per_host == 50
    assert parsed.top_agents == 5
    assert parsed.failed_turns == 3
    assert parsed.as_json is True


def test_print_fleet_activity_json_and_text(capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[dict[str, object]] = []
    snapshot = {
        "observed_at": "2026-12-26T04:00:00Z",
        "messages": [
            {
                "host": "node-a",
                "agent": "0198c1a0-0000-7000-8000-000000000301",
                "alias": 7,
                "label": "Demo",
                "inbox_id": 4,
                "kind": "question_answer",
                "principal": "user:demo",
                "operation_key": "k1",
                "received_at": "2026-12-26T03:00:00Z",
                "text": "line1\nline2\tval",
            }
        ],
        "metrics_by_host": {
            "node-a": {
                "user_messages": 1,
                "spawned_agents": 2,
                "turns": 3,
                "failed_turns": 1,
                "active_work_seconds": 42.5,
                "model_calls": 4,
                "tokens_in": 100,
                "tokens_out": 50,
                "tokens_reasoning": 5,
                "cache_read": 10,
                "cost_usd": 0.125,
                "messages_truncated": False,
            }
        },
        "totals": {
            "user_messages": 1,
            "spawned_agents": 2,
            "turns": 3,
            "failed_turns": 1,
            "active_work_seconds": 42.5,
            "model_calls": 4,
            "tokens_in": 100,
            "tokens_out": 50,
            "tokens_reasoning": 5,
            "cache_read": 10,
            "cost_usd": 0.125,
        },
        "top_agents": [],
        "failed_turn_samples": [],
        "host_watermarks": {"node-a": "2026-12-26T04:00:00Z"},
        "unavailable_hosts": ["node-c"],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/fleet/activity"
        seen.append(_OBJECT.validate_json(request.content))
        return httpx.Response(200, json=snapshot)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_fleet_activity(
        client,
        FleetActivityOptions(
            since="2026-12-26T01:00:00Z",  # time-bomb-ok: fixed fixture payload
            since_host=["node-a=2026-12-26T02:00:00Z"],
            exclude_agent=["0198c1a0-0000-7000-8000-000000000302"],
            no_messages=True,
            limit_per_host=10,
            top_agents=5,
            failed_turns=3,
            as_json=True,
        ),
    )
    out_json = capsys.readouterr()
    assert json.loads(out_json.out)["unavailable_hosts"] == ["node-c"]
    assert seen == [
        {
            "since": "2026-12-26T01:00:00Z",  # time-bomb-ok: fixed fixture payload
            "since_by_host": {"node-a": "2026-12-26T02:00:00Z"},
            "exclude_agents": ["0198c1a0-0000-7000-8000-000000000302"],
            "include_messages": False,
            "limit_per_host": 10,
            "top_agents_limit": 5,
            "failed_turns_limit": 3,
        }
    ]

    print_fleet_activity(client, FleetActivityOptions(as_json=False))
    out_text = capsys.readouterr()
    assert "totals\tmessages=1\tspawns=2\tturns=3" in out_text.out
    assert "line1 line2 val" in out_text.out
    assert "incomplete: node-c" in out_text.err

    with pytest.raises(ValueError, match="HOST=ISO"):
        print_fleet_activity(client, FleetActivityOptions(since_host=["missing-equals"]))
