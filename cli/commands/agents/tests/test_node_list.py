from __future__ import annotations

import json

import httpx
import pytest

from cli.commands.agents.node_client import (
    LabelOptions,
    ListOptions,
    TimelineOptions,
    print_agents,
    print_timeline,
    set_label,
)

_CODEX_WORKER = "0190a000-0000-7f97-859e-d676265c011b"
_NATIVE = "0198c1a0-0000-7000-8000-000000000001"
_ROSTER = {
    "agents": [
        {
            "agent": _NATIVE,
            "generation": 0,
            "harness": "meiva",
            "node": "air",
            "display_to_user": True,
            "label": "Reviewer",
            "alias": 7,
        },
        {
            "agent": _CODEX_WORKER,
            "generation": 0,
            "harness": "codex",
            "node": "air",
            "display_to_user": False,
            "alias": 9759,
        },
    ]
}


def _client(seen: list[str]) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/agents":
            return httpx.Response(200, json=_ROSTER)
        return httpx.Response(200, json={"entries": [], "next_after_id": None})

    return httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))


def test_ls_prints_every_harness_and_hidden_workers_without_a_cap(
    capsys: pytest.CaptureFixture[str],
) -> None:
    print_agents(_client([]), ListOptions(query="", limit=None))
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "alias\tuuid\tnode\tharness\tvisible\tlabel",
        f"7\t{_NATIVE}\tair\tmeiva\tyes\tReviewer",
        f"9759\t{_CODEX_WORKER}\tair\tcodex\tno\t-",
    ]
    assert err == ""


def test_ls_says_how_many_agents_a_limit_left_out(capsys: pytest.CaptureFixture[str]) -> None:
    print_agents(_client([]), ListOptions(query="", limit=1))
    out, err = capsys.readouterr()
    assert out.splitlines()[1:] == [f"7\t{_NATIVE}\tair\tmeiva\tyes\tReviewer"]
    assert err == "1 more agent(s); raise --limit or narrow --query\n"


def test_timeline_sends_a_codex_worker_number_as_typed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[str] = []
    print_timeline(_client(seen), TimelineOptions(agent_id=9759, after_id=None, limit=None))
    assert seen == ["/api/agents/9759/timeline"]
    assert json.loads(capsys.readouterr().out) == {"entries": [], "next_after_id": None}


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
    set_label(_label_client(seen, reply), LabelOptions(agent_id=9759, text="Reviewer"))
    assert seen == [("/api/agents/9759/label", {"label": "Reviewer"})]
    assert capsys.readouterr().out == f"{_CODEX_WORKER}\tReviewer\n"

    cleared = httpx.Response(200, json={"agent": _CODEX_WORKER, "label": None})
    set_label(_label_client(seen, cleared), LabelOptions(agent_id=9759, text=""))
    assert seen[-1] == ("/api/agents/9759/label", {"label": ""})
    assert capsys.readouterr().out == f"{_CODEX_WORKER}\t-\n"


def test_label_reports_the_host_refusal() -> None:
    refused = httpx.Response(400, json={"error": "a label holds no control characters"})
    with pytest.raises(ValueError, match="label refused: a label holds no control"):
        set_label(_label_client([], refused), LabelOptions(agent_id=7, text="a\tb"))


def test_ls_names_a_host_that_did_not_answer(capsys: pytest.CaptureFixture[str]) -> None:
    roster = {**_ROSTER, "incomplete_nodes": ["mini"]}

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=roster)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_agents(client, ListOptions(query="", limit=None))
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 3
    assert err == "incomplete: mini\n"
