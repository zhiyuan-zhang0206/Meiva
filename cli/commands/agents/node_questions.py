# meiva:note
# `meiva agents questions` and `meiva agents answer` — one agent's open questions (meiva.ui.ask),
# read and settled through the Node gateway.
#
# The gateway settles all of an agent's open questions in one submission, so `answer` reads the
# agent's open set, requires every one to be answered or skipped once, and posts the set it just
# read. A changed set is the gateway's 409: nothing is settled and the open ids are printed.
#
# The host serves a placed agent's questions only on its placement-scoped route, so both verbs
# read the agent's current generation and send it as `?generation=`. The unscoped route answers
# only External MCP agents and refuses every placed agent with a 404. The generation comes from
# the cluster-wide live roster opened on this agent (`/api/chat/live/agents?focus=<uuid>`), the
# lookup the Chat UI uses: it lists the agent whichever node hosts it and even when it is a hidden
# worker, which the local `GET /api/agents` roster does not.
# meiva:link cli/docs/operator-surfaces/operator-surfaces.md

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

import httpx
from pydantic import BaseModel, JsonValue

from base.api_contracts.question import parse_question, question_instructions

type ResolveAgent = Callable[[httpx.Client, int | UUID], UUID]

_AGENTS = "/api/agents"
_LIVE_ROSTER = "/api/chat/live/agents"


@dataclass(frozen=True)
class QuestionsOptions:
    agent_id: int | UUID


@dataclass(frozen=True)
class AnswerOptions:
    agent_id: int | UUID
    answer: list[str] | None
    skip: list[int] | None
    skip_all: bool
    operation_key: str | None
    node_operation_id: UUID | None


class _Question(BaseModel):
    id: int
    title: str
    content: str | None = None
    question: JsonValue = None


class _Open(BaseModel):
    open: list[_Question]


class _Placement(BaseModel):
    agent: UUID
    generation: int


class _Roster(BaseModel):
    agents: list[_Placement]
    incomplete_nodes: list[str] = []


def _generation(client: httpx.Client, agent: UUID) -> int:
    response = client.get(_LIVE_ROSTER, params={"focus": str(agent)}).raise_for_status()
    roster = _Roster.model_validate_json(response.content)
    found = [row for row in roster.agents if row.agent == agent]
    if len(found) > 1:
        raise ValueError(f"agent {agent} is listed more than once by the cluster roster")
    if not found:
        silent = (
            f"; nodes that did not answer: {', '.join(roster.incomplete_nodes)}"
            if roster.incomplete_nodes
            else ""
        )
        raise ValueError(f"agent {agent} is not hosted on any node of the cluster roster{silent}")
    return found[0].generation


def _open_questions(client: httpx.Client, agent: UUID, generation: int) -> list[_Question]:
    response = client.get(
        f"{_AGENTS}/{agent}/questions", params={"generation": generation}
    ).raise_for_status()
    return _Open.model_validate_json(response.content).open


def print_questions(client: httpx.Client, resolve: ResolveAgent, opts: QuestionsOptions) -> None:
    agent = resolve(client, opts.agent_id)
    questions = _open_questions(client, agent, _generation(client, agent))
    if not questions:
        print("No open questions.")
        return
    for index, question in enumerate(questions, start=1):
        print(f"[{index}/{len(questions)}] #{question.id} {question.title}")
        if question.content:
            print(f"    {question.content[:120]}")
        if question.question is not None:
            print(question_instructions(parse_question(question.question)))


def _id_and_text(value: str) -> tuple[int, str]:
    number, separator, text = value.partition("=")
    if not separator or not number.isdigit() or not text:
        raise ValueError(f"--answer {value!r} expects ID=TEXT")
    return int(number), text


def _results(opts: AnswerOptions, open_ids: list[int]) -> list[dict[str, JsonValue]]:
    if opts.skip_all:
        if opts.answer or opts.skip:
            raise ValueError("--skip-all settles every question; drop --answer and --skip")
        return [{"id": question_id, "skip": True} for question_id in open_ids]
    answers = [_id_and_text(value) for value in opts.answer or []]
    skips = opts.skip or []
    given = sorted([question_id for question_id, _ in answers] + skips)
    if given != sorted(open_ids):
        raise ValueError(
            f"every open question must be answered or skipped once; open: {open_ids}, "
            f"given: {given}"
        )
    replies: list[dict[str, JsonValue]] = [
        {"id": question_id, "reply": text} for question_id, text in answers
    ]
    return replies + [{"id": question_id, "skip": True} for question_id in skips]


def answer_questions(client: httpx.Client, resolve: ResolveAgent, opts: AnswerOptions) -> int:
    agent = resolve(client, opts.agent_id)
    generation = _generation(client, agent)
    open_ids = [question.id for question in _open_questions(client, agent, generation)]
    if not open_ids:
        print("No open questions.")
        return 0
    results = _results(opts, open_ids)
    key = opts.operation_key
    if key is None:
        if opts.node_operation_id is None:
            raise ValueError("a new submission needs an operation id from the entry")
        key = str(opts.node_operation_id)
        print(f"meiva agents: retry with --operation-key {key}", file=sys.stderr, flush=True)
    response = client.post(
        f"{_AGENTS}/{agent}/questions/answers",
        params={"generation": generation},
        json={"operation_key": key, "answers": {"expected_ids": open_ids, "results": results}},
    )
    if response.status_code == 409:
        latest = [question.id for question in _Open.model_validate_json(response.content).open]
        print(f"meiva agents: the open questions changed, nothing settled; open now: {latest}")
        return 1
    _ = response.raise_for_status()
    print(f"settled {len(open_ids)} question(s)")
    return 0
