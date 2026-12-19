from __future__ import annotations

import json
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from cli.commands.agents.node_questions import (
    AnswerOptions,
    QuestionsOptions,
    answer_questions,
    node_operation_key,
    print_questions,
)

_NEW_OPERATION = UUID("00000000-0000-4000-8000-00000000f015")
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


# meiva:note
# The CLI sends the agent as the user typed it (here number 42): no alias lookup, no roster
# read, no query. Finding the agent's host is the host's job
# (`interactions/user_routing/current_placement.py`).
def _client(posted: list[dict[str, object]], *, post_status: int = 200) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.params == httpx.QueryParams(), "the CLI pins no placement"
        if request.method == "GET":
            assert request.url.path == "/api/agents/42/questions"
            return httpx.Response(200, json=_OPEN)
        assert request.url.path == "/api/agents/42/questions/answers"
        posted.append(json.loads(request.content))
        if post_status == 409:
            return httpx.Response(409, json={"code": "questions_changed", "open": _OPEN["open"]})
        return httpx.Response(
            200,
            json={
                "agent": "0190a000-0000-7000-8000-000000000001",
                "operation_key": posted[-1]["operation_key"],
                "inbox_id": 1,
            },
        )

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
        node_operation_id=None if key else _NEW_OPERATION,
    )


def test_questions_print_each_open_question_with_how_to_reply(
    capsys: pytest.CaptureFixture[str],
) -> None:
    print_questions(_client([]), QuestionsOptions(agent_id=42))
    out = capsys.readouterr().out
    assert "[1/2] #3 Ship it?" in out
    assert "[2/2] #5 Which branch?" in out
    assert "Reply with your answer." in out


def test_questions_reject_a_legacy_allow_other_choice(
    capsys: pytest.CaptureFixture[str],
) -> None:
    legacy = {
        "open": [
            {
                "id": 3,
                "title": "Ship it?",
                "content": None,
                "created_at": "2026-12-16T00:00:00Z",
                "question": {
                    "type": "single_select",
                    "options": [{"id": "yes", "label": "Yes"}],
                    "allow_other": True,
                },
            }
        ]
    }

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=legacy)

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    with pytest.raises(ValidationError):
        print_questions(client, QuestionsOptions(agent_id=42))


def test_answer_posts_the_open_set_it_read_with_one_outcome_each() -> None:
    posted: list[dict[str, object]] = []
    assert answer_questions(_client(posted), _answer(answer=["3=yes"], skip=[5])) == 0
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
    assert answer_questions(_client(posted), _answer(skip_all=True)) == 0
    assert posted[0]["answers"] == {
        "expected_ids": [3, 5],
        "results": [{"id": 3, "skip": True}, {"id": 5, "skip": True}],
    }


# meiva:note
# The gateway settles an agent's questions only as a whole set, so a partial answer is refused
# before anything is posted rather than half-settling what the user saw.
def test_an_answer_that_misses_an_open_question_posts_nothing() -> None:
    posted: list[dict[str, object]] = []
    with pytest.raises(ValueError, match="every open question"):
        _ = answer_questions(_client(posted), _answer(answer=["3=yes"]))
    assert posted == []


def test_a_changed_open_set_settles_nothing_and_prints_the_new_ids(
    capsys: pytest.CaptureFixture[str],
) -> None:
    posted: list[dict[str, object]] = []
    code = answer_questions(_client(posted, post_status=409), _answer(skip_all=True))
    assert code == 1
    assert "open now: [3, 5]" in capsys.readouterr().out


def test_a_new_submission_prints_its_retry_key_before_posting(
    capsys: pytest.CaptureFixture[str],
) -> None:
    posted: list[dict[str, object]] = []
    assert answer_questions(_client(posted), _answer(skip_all=True, key=None)) == 0
    err = capsys.readouterr().err
    # A new answer is user chat, so its key carries the Node user prefix the host admits.
    key = node_operation_key(_NEW_OPERATION)
    assert posted[0]["operation_key"] == key
    assert f"--operation-key {key}" in err
