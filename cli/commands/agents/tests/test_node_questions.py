from __future__ import annotations

import json
from collections.abc import Mapping
from uuid import UUID

import httpx
import pytest

from cli.commands.agents.node_questions import (
    AnswerOptions,
    QuestionsOptions,
    answer_questions,
    print_questions,
)

_AGENT = UUID("0190a000-0000-7000-8000-00000000f00d")
_OPEN = {
    "open": [
        {
            "id": 3,
            "title": "Ship it?",
            "content": None,
            "created_at": "2026-12-16T00:00:00Z",
            "question": {"type": "text"},
        },
        {
            "id": 5,
            "title": "Which branch?",
            "content": "pick one",
            "created_at": "2026-12-16T00:00:00Z",
            "question": {"type": "text"},
        },
    ]
}


def _resolve(_client: httpx.Client, supplied: int | UUID) -> UUID:
    assert supplied == 42
    return _AGENT


_GENERATION = 3
_ROSTER = {
    "agents": [
        {"agent": str(_AGENT), "generation": _GENERATION, "harness": "codex", "node": "n1"},
        {
            "agent": "0190a000-0000-75d1-839a-1e5d7970e0f8",
            "generation": 0,
            "harness": "codex",
            "node": "n2",
        },
    ]
}


def _client(
    posted: list[dict[str, object]],
    *,
    post_status: int = 200,
    roster: Mapping[str, object] = _ROSTER,
) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/agents":
            return httpx.Response(200, json=roster)
        assert request.url.params.get("generation") == str(_GENERATION)
        if request.method == "GET":
            assert request.url.path == f"/api/agents/{_AGENT}/questions"
            return httpx.Response(200, json=_OPEN)
        assert request.url.path == f"/api/agents/{_AGENT}/questions/answers"
        posted.append(json.loads(request.content))
        if post_status == 409:
            return httpx.Response(409, json={"code": "questions_changed", "open": _OPEN["open"]})
        return httpx.Response(200, json={"inbox_id": 1})

    return httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))


def _answer(
    *,
    answer: list[str] | None = None,
    skip: list[int] | None = None,
    skip_all: bool = False,
    key: str | None = "op-1",
) -> AnswerOptions:
    return AnswerOptions(
        agent_id=42,
        answer=answer,
        skip=skip,
        skip_all=skip_all,
        operation_key=key,
        node_operation_id=None if key else UUID("0190a000-0000-7215-8b34-cd668fb1bbf8"),
    )


def test_questions_print_each_open_question_with_how_to_reply(
    capsys: pytest.CaptureFixture[str],
) -> None:
    print_questions(_client([]), _resolve, QuestionsOptions(agent_id=42))
    out = capsys.readouterr().out
    assert "[1/2] #3 Ship it?" in out
    assert "[2/2] #5 Which branch?" in out
    assert "Reply with your answer." in out


def test_answer_posts_the_open_set_it_read_with_one_outcome_each() -> None:
    posted: list[dict[str, object]] = []
    assert answer_questions(_client(posted), _resolve, _answer(answer=["3=yes"], skip=[5])) == 0
    assert posted == [
        {
            "operation_key": "op-1",
            "answers": {
                "expected_ids": [3, 5],
                "results": [{"id": 3, "reply": "yes"}, {"id": 5, "skip": True}],
            },
        }
    ]


def test_skip_all_skips_every_open_question() -> None:
    posted: list[dict[str, object]] = []
    assert answer_questions(_client(posted), _resolve, _answer(skip_all=True)) == 0
    assert posted[0]["answers"] == {
        "expected_ids": [3, 5],
        "results": [{"id": 3, "skip": True}, {"id": 5, "skip": True}],
    }


# meiva:note
# A placed agent's questions are served only on its placement-scoped route; without a roster
# generation the command stops before reading or settling anything.
def test_an_agent_absent_from_the_roster_reads_nothing() -> None:
    posted: list[dict[str, object]] = []
    client = _client(posted, roster={"agents": []})
    with pytest.raises(ValueError, match="absent from the Node roster"):
        print_questions(client, _resolve, QuestionsOptions(agent_id=42))
    with pytest.raises(ValueError, match="absent from the Node roster"):
        _ = answer_questions(client, _resolve, _answer(skip_all=True))
    assert posted == []


# meiva:note
# The gateway settles an agent's questions only as a whole set, so a partial answer is refused
# before anything is posted rather than half-settling what the operator saw.
def test_an_answer_that_misses_an_open_question_posts_nothing() -> None:
    posted: list[dict[str, object]] = []
    with pytest.raises(ValueError, match="every open question"):
        _ = answer_questions(_client(posted), _resolve, _answer(answer=["3=yes"]))
    assert posted == []


def test_a_changed_open_set_settles_nothing_and_prints_the_new_ids(
    capsys: pytest.CaptureFixture[str],
) -> None:
    posted: list[dict[str, object]] = []
    code = answer_questions(_client(posted, post_status=409), _resolve, _answer(skip_all=True))
    assert code == 1
    assert "open now: [3, 5]" in capsys.readouterr().out


def test_a_new_submission_prints_its_retry_key_before_posting(
    capsys: pytest.CaptureFixture[str],
) -> None:
    posted: list[dict[str, object]] = []
    assert answer_questions(_client(posted), _resolve, _answer(skip_all=True, key=None)) == 0
    err = capsys.readouterr().err
    assert posted[0]["operation_key"] == "0190a000-0000-7215-8b34-cd668fb1bbf8"
    assert "--operation-key 0190a000-0000-7215-8b34-cd668fb1bbf8" in err
