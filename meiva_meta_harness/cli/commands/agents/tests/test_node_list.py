from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from base.api_contracts.host.agent_roster import AgentRoster, RosterAgent
from meiva_meta_harness.cli.commands.agents.node_client import (
    LabelOptions,
    ListOptions,
    TimelineOptions,
    print_agents,
    print_timeline,
    set_label,
)

_CODEX_WORKER = "0198c1a0-0000-7000-8000-000000000002"
_NATIVE = "0198c1a0-0000-7000-8000-000000000001"
_UNNUMBERED = "0190a000-0000-7000-8000-00000000f00e"


def _row(
    agent: str, harness: str, visible: bool, alias: int | None, label: str | None
) -> RosterAgent:
    return RosterAgent.model_validate_json(
        json.dumps(
            {
                "agent": agent,
                "harness": harness,
                "node": "air",
                "display_to_user": visible,
                "alias": alias,
                "label": label,
                "last_active_at": None,
            }
        )
    )


_ROSTER = AgentRoster(
    unavailable_hosts=(),
    agents=(
        _row(_NATIVE, "meiva", True, 7, "Reviewer"),
        _row(_CODEX_WORKER, "codex", False, 9126, None),
        _row(_UNNUMBERED, "claude_code", True, None, None),
    ),
).model_dump(mode="json")


def _client(seen: list[str]) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/agents":
            return httpx.Response(200, json=_ROSTER)
        return httpx.Response(
            200,
            json={
                "head_seq": "0",
                "head_rev": "0",
                "items": [],
                "next_before_seq": None,
                "next_after_seq": None,
                "active_turn_id": None,
                "run_status": "idle",
                "server_now": "2026-12-16T00:00:00Z",
            },
        )

    return httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))


def test_ls_prints_every_harness_and_hidden_workers_without_a_cap(
    capsys: pytest.CaptureFixture[str],
) -> None:
    print_agents(_client([]), ListOptions(query="", limit=None))
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "alias\tuuid\tnode\tharness\tvisible\tlabel\tlast_active_at",
        f"7\t{_NATIVE}\tair\tmeiva\tyes\tReviewer\t-",
        f"9126\t{_CODEX_WORKER}\tair\tcodex\tno\t-\t-",
        f"-\t{_UNNUMBERED}\tair\tclaude_code\tyes\t-\t-",
    ]
    assert err == ""


def test_ls_says_how_many_agents_a_limit_left_out(capsys: pytest.CaptureFixture[str]) -> None:
    print_agents(_client([]), ListOptions(query="", limit=1))
    out, err = capsys.readouterr()
    assert out.splitlines()[1:] == [f"7\t{_NATIVE}\tair\tmeiva\tyes\tReviewer\t-"]
    assert err == "2 more agent(s); raise --limit or narrow --query\n"


@pytest.mark.parametrize("alias", [9126, 18], ids=["cluster", "external"])
def test_timeline_sends_peer_alias_to_the_host(
    capsys: pytest.CaptureFixture[str],
    alias: int,
) -> None:
    seen: list[str] = []
    print_timeline(_client(seen), TimelineOptions(agent_id=alias, after=None, limit=None))
    assert seen == [f"/api/agents/{alias}/timeline"]
    assert json.loads(capsys.readouterr().out) == {
        "head_seq": "0",
        "head_rev": "0",
        "items": [],
        "next_before_seq": None,
        "next_after_seq": None,
        "active_turn_id": None,
        "run_status": "idle",
        "server_now": "2026-12-16T00:00:00Z",
    }


def test_timeline_forwards_an_after_seq_cursor(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[httpx.URL] = []
    page: dict[str, object] = {
        "head_seq": "2",
        "head_rev": "2",
        "items": [],
        "next_before_seq": None,
        "next_after_seq": "2",
        "active_turn_id": None,
        "run_status": "idle",
        "server_now": "2026-12-16T00:00:00Z",
    }

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json=page)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_timeline(
        client,
        TimelineOptions(agent_id=7, after="9", limit=3),
    )
    assert seen == [httpx.URL("http://127.0.0.1:1/api/agents/7/timeline?after_seq=9&limit=3")]
    assert json.loads(capsys.readouterr().out) == page


def test_timeline_prints_every_host_field_unchanged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    page: dict[str, object] = {
        "head_seq": "2",
        "head_rev": "3",
        "items": [],
        "next_before_seq": None,
        "next_after_seq": None,
        "active_turn_id": None,
        "run_status": "idle",
        "server_now": "2026-12-16T00:00:00Z",
    }

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_timeline(client, TimelineOptions(agent_id=7, after=None, limit=None))
    assert json.loads(capsys.readouterr().out) == page


def _label_client(seen: list[tuple[str, object]], reply: httpx.Response) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return reply

    return httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))


def test_label_posts_the_text_and_prints_what_the_agent_now_shows(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[tuple[str, object]] = []
    reply = httpx.Response(200, json={"agent": _CODEX_WORKER, "label": "Reviewer"})
    set_label(_label_client(seen, reply), LabelOptions(agent_id=9126, text="Reviewer"))
    assert seen == [("/api/agents/9126/label", {"label": "Reviewer"})]
    assert capsys.readouterr().out == f"{_CODEX_WORKER}\tReviewer\n"

    cleared = httpx.Response(200, json={"agent": _CODEX_WORKER, "label": None})
    set_label(_label_client(seen, cleared), LabelOptions(agent_id=9126, text=""))
    assert seen[-1] == ("/api/agents/9126/label", {"label": ""})
    assert capsys.readouterr().out == f"{_CODEX_WORKER}\t-\n"


def test_label_reports_the_host_refusal() -> None:
    refused = httpx.Response(400, json={"error": "a label holds no control characters"})
    with pytest.raises(ValueError, match="label refused: a label holds no control"):
        set_label(_label_client([], refused), LabelOptions(agent_id=7, text="Reviewer"))


def test_ls_names_a_host_that_did_not_answer(capsys: pytest.CaptureFixture[str]) -> None:
    roster = {**_ROSTER, "unavailable_hosts": ["mini"]}

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=roster)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_agents(client, ListOptions(query="", limit=None))
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 4
    assert err == "incomplete: mini\n"


def test_ls_reports_and_skips_a_bad_row_between_valid_rows(
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, broken, last = _ROSTER["agents"]
    roster = {
        "unavailable_hosts": [],
        "agents": [first, {**broken, "display_to_user": "yes"}, last],
    }

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=roster)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_agents(client, ListOptions(query="", limit=None))
    out, err = capsys.readouterr()
    assert out.splitlines()[1:] == [
        f"7\t{_NATIVE}\tair\tmeiva\tyes\tReviewer\t-",
        f"-\t{_UNNUMBERED}\tair\tclaude_code\tyes\t-\t-",
    ]
    assert "skipped roster row 2" in err and "display_to_user" in err


def test_ls_rejects_a_malformed_envelope() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"agents": {"not": "a list"}})

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    with pytest.raises(ValidationError, match="agents"):
        print_agents(client, ListOptions(query="", limit=None))


def test_ls_prints_the_last_activity_and_a_query_does_not_match_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, second, _ = _ROSTER["agents"]
    roster = {
        "unavailable_hosts": [],
        "agents": [{**first, "last_active_at": "2026-12-16T09:00:00Z"}, second],
    }

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=roster)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_agents(client, ListOptions(query="", limit=None))
    assert capsys.readouterr().out.splitlines()[1].endswith("\t2026-12-16T09:00:00+00:00")

    print_agents(client, ListOptions(query="2026-12-16", limit=None))
    assert len(capsys.readouterr().out.splitlines()) == 1
