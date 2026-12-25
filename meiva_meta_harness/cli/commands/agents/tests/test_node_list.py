from __future__ import annotations

import json
from uuid import UUID

import httpx
import pytest

from base.api_contracts.host.agent_roster import AgentRoster, RosterAgent
from meiva_meta_harness.cli.commands.agents.node_client import (
    LabelOptions,
    ListOptions,
    NestOptions,
    TimelineOptions,
    VisibilityOptions,
    print_agents,
    print_timeline,
    set_label,
    set_nest,
    set_visibility,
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


_ROSTER_MODEL = AgentRoster(
    unavailable_hosts=(),
    agents=(
        _row(_NATIVE, "meiva", True, 7, "Reviewer"),
        _row(_CODEX_WORKER, "codex", False, 9126, None),
        _row(_UNNUMBERED, "claude_code", True, None, None),
    ),
)
_ROSTER = _ROSTER_MODEL.model_dump(mode="json")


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
    first, broken, last = _ROSTER_MODEL.agents
    roster = {
        "unavailable_hosts": [],
        "agents": [
            first.model_dump(mode="json"),
            {**broken.model_dump(mode="json"), "display_to_user": "yes"},
            last.model_dump(mode="json"),
        ],
    }

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=roster)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_agents(client, ListOptions(query="", limit=None))
    out, err = capsys.readouterr()
    assert out.splitlines()[1:] == [
        f"7\t{_NATIVE}\tair\tmeiva\tyes\tReviewer\t-\t-",
        f"-\t{_UNNUMBERED}\tair\tclaude_code\tyes\t-\t-\t-",
    ]
    assert "skipped roster row 2" in err and "display_to_user" in err


def test_nest_resolves_aliases_and_posts_the_new_parent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[tuple[str, str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_ROSTER)
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(
            200,
            json={
                "agent": _CODEX_WORKER,
                "nested_under": _NATIVE,
                "applied": {"node": "air", "seq": 3},
            },
        )

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    set_nest(client, NestOptions(agent_id=9126, under=7))
    assert seen == [("POST", f"/api/agents/{_CODEX_WORKER}/nest", {"nested_under": _NATIVE})]
    assert capsys.readouterr().out == f"{_CODEX_WORKER}\t{_NATIVE}\n"


def test_unnest_posts_a_null_parent(capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[tuple[str, str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_ROSTER)
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"agent": _CODEX_WORKER, "nested_under": None})

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    set_nest(client, NestOptions(agent_id=9126, under=None))
    assert seen == [("POST", f"/api/agents/{_CODEX_WORKER}/nest", {"nested_under": None})]
    assert capsys.readouterr().out == f"{_CODEX_WORKER}\t-\n"


def test_nest_refuses_an_unknown_alias() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ROSTER)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    with pytest.raises(ValueError, match="no agent has alias 404"):
        set_nest(client, NestOptions(agent_id=7, under=404))


def test_nest_reports_the_host_refusal() -> None:
    refused = httpx.Response(400, json={"error": "an Agent cannot be nested under itself"})

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_ROSTER)
        return refused

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    with pytest.raises(ValueError, match="nest refused: an Agent cannot be nested under itself"):
        set_nest(client, NestOptions(agent_id=7, under=7))


_WAITING = {"harness": "codex", "model": "gpt-6.2-sol", "reasoning_effort": "low"}


@pytest.mark.parametrize(
    ("waiting", "text"),
    [
        (_WAITING, "codex gpt-6.2-sol low"),
        ({**_WAITING, "problem": "no\nlogin"}, "codex gpt-6.2-sol low (no login)"),
    ],
)
def test_ls_shows_the_settings_that_wait_for_the_end_of_the_turn(
    capsys: pytest.CaptureFixture[str], waiting: dict[str, str], text: str
) -> None:
    row = {**_ROSTER["agents"][0], "pending_runtime": waiting}

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unavailable_hosts": [], "agents": [row]})

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    print_agents(client, ListOptions(query="", limit=None))
    out, err = capsys.readouterr()
    header, shown = out.splitlines()
    assert header.split("\t")[-1] == "after_turn" and shown.split("\t")[-1] == text
    assert err == ""


def _chat_view_receipt(agent: str, *, hidden: bool) -> dict[str, object]:
    return {
        "agent": agent,
        "chat_view": {
            "hidden": hidden,
            "unread": False,
            "seen_seq": "0",
            "manual_unread_revision": None,
            "has_open_question": False,
        },
    }


def test_hide_and_unhide_accept_aliases_and_uuids_and_emit_text_or_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[tuple[str, object]] = []
    replies = {
        "/api/agents/9126/view": httpx.Response(
            200, json=_chat_view_receipt(_CODEX_WORKER, hidden=True)
        ),
        f"/api/agents/{_NATIVE}/view": httpx.Response(
            200, json=_chat_view_receipt(_NATIVE, hidden=True)
        ),
    }

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return replies[request.url.path]

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    code = set_visibility(
        client,
        VisibilityOptions(agent_ids=[9126, UUID(_NATIVE)], as_json=False),
        hidden=True,
    )
    assert code == 0
    assert seen == [
        ("/api/agents/9126/view", {"action": "set_chat_visibility", "hidden": True}),
        (f"/api/agents/{_NATIVE}/view", {"action": "set_chat_visibility", "hidden": True}),
    ]
    assert capsys.readouterr().out.splitlines() == [
        f"{_CODEX_WORKER}\thidden",
        f"{_NATIVE}\thidden",
    ]

    replies["/api/agents/9126/view"] = httpx.Response(
        200, json=_chat_view_receipt(_CODEX_WORKER, hidden=False)
    )
    code = set_visibility(client, VisibilityOptions(agent_ids=[9126], as_json=True), hidden=False)
    assert code == 0
    assert json.loads(capsys.readouterr().out) == [_chat_view_receipt(_CODEX_WORKER, hidden=False)]


def test_hide_reports_partial_failures_and_exits_nonzero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/agents/404/view":
            return httpx.Response(404, json={"error": "no agent holds this number"})
        return httpx.Response(200, json=_chat_view_receipt(_NATIVE, hidden=True))

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    code = set_visibility(
        client,
        VisibilityOptions(agent_ids=[404, UUID(_NATIVE)], as_json=True),
        hidden=True,
    )
    out, err = capsys.readouterr()
    assert code == 1
    assert json.loads(out) == [_chat_view_receipt(_NATIVE, hidden=True)]
    assert err == "meiva agents hide: 404: no agent holds this number\n"
