from __future__ import annotations

import argparse
import json
from dataclasses import dataclass

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.boundary.options import options
from meiva_meta_harness.cli.commands.agents.node_client import (
    UserMessagesOptions,
    print_user_messages,
)
from meiva_meta_harness.cli.commands.agents.parsers import add_agents_parser

_OBJECT = TypeAdapter(dict[str, object])


@dataclass(frozen=True)
class _ParsedUserMessages(UserMessagesOptions):
    agents_cmd: str = ""


def test_user_messages_parser_accepts_flags() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    add_agents_parser(sub)

    args = parser.parse_args(
        [
            "agents",
            "user-messages",
            "--since",
            "2026-12-26T01:00:00Z",
            "--since-host",
            "node-a=2026-12-26T02:00:00Z",
            "--since-host",
            "node-b=2026-12-26T03:00:00+00:00",
            "--limit-per-host",
            "50",
            "--json",
        ]
    )
    parsed = options(args, _ParsedUserMessages)
    assert parsed.agents_cmd == "user-messages"
    assert parsed.since == "2026-12-26T01:00:00Z"
    assert parsed.since_host == [
        "node-a=2026-12-26T02:00:00Z",
        "node-b=2026-12-26T03:00:00+00:00",
    ]
    assert parsed.limit_per_host == 50
    assert parsed.as_json is True


def test_print_user_messages_json_and_text(capsys: pytest.CaptureFixture[str]) -> None:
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
        "host_watermarks": {"node-a": "2026-12-26T03:00:00Z"},
        "unavailable_hosts": ["node-c"],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/user-messages"
        seen.append(_OBJECT.validate_json(request.content))
        return httpx.Response(200, json=snapshot)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_user_messages(
        client,
        UserMessagesOptions(
            since="2026-12-26T01:00:00Z",  # time-bomb-ok: fixed fixture payload
            since_host=["node-a=2026-12-26T02:00:00Z"],
            limit_per_host=10,
            as_json=True,
        ),
    )
    out_json = capsys.readouterr()
    assert json.loads(out_json.out)["unavailable_hosts"] == ["node-c"]
    assert seen == [
        {
            "since": "2026-12-26T01:00:00Z",  # time-bomb-ok: fixed fixture payload
            "since_by_host": {"node-a": "2026-12-26T02:00:00Z"},
            "limit_per_host": 10,
        }
    ]

    print_user_messages(client, UserMessagesOptions(as_json=False))
    out_text = capsys.readouterr()
    assert "line1 line2 val" in out_text.out
    assert "incomplete: node-c" in out_text.err

    with pytest.raises(ValueError, match="HOST=ISO"):
        print_user_messages(client, UserMessagesOptions(since_host=["missing-equals"]))
