# meiva:note
# `meiva agents questions` and `meiva agents answer` — one agent's open questions (meiva.ui.ask),
# read and settled through the Node gateway.
#
# The gateway settles all of an agent's open questions in one submission, so `answer` reads the
# agent's open set, requires every one to be answered or skipped once, and posts the set it just
# read. A changed set is the gateway's 409: nothing is settled and the open ids are printed.
#
# Both verbs address the agent by the UUID or number the operator typed. The host resolves the
# number and finds where the agent lives (this node, another node through its operator relay, or
# the External MCP bridge); the CLI reads no roster.
# meiva:link cli/docs/operator-surfaces/operator-surfaces.md

from __future__ import annotations

import sys
from dataclasses import dataclass
from uuid import UUID

import httpx
from pydantic import ValidationError

from base.agents.questions.model import OpenQuestionsFeed, PendingQuestion, QuestionsChanged
from base.api_contracts.ask import AnswerQuestions, QuestionResult
from base.api_contracts.idempotency import NODE_SEND_OPERATION_PREFIX
from base.api_contracts.question import parse_question, question_instructions
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.operator.contracts import (
    QuestionAnswerReceipt,
)

_AGENTS = "/api/agents"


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


def node_operation_key(identifier: UUID) -> str:
    """The key of a new operator chat operation (a send or a question answer) the host admits."""
    if identifier.version != 4:
        raise ValueError("a Node operator operation id must be a random (version 4) UUID")
    return f"{NODE_SEND_OPERATION_PREFIX}{identifier}"


def _open_questions(client: httpx.Client, agent: int | UUID) -> list[PendingQuestion]:
    response = client.get(f"{_AGENTS}/{agent}/questions").raise_for_status()
    return OpenQuestionsFeed.model_validate_json(response.content).open


def print_questions(client: httpx.Client, opts: QuestionsOptions) -> None:
    agent = opts.agent_id
    questions = _open_questions(client, agent)
    if not questions:
        print("No open questions.")
        return
    for index, question in enumerate(questions, start=1):
        print(f"[{index}/{len(questions)}] #{question.id} {question.title}")
        if question.content:
            print(f"    {question.content[:120]}")
        print(question_instructions(parse_question(question.question)))


def _id_and_text(value: str) -> tuple[int, str]:
    number, separator, text = value.partition("=")
    if not separator or not number.isdigit() or not text:
        raise ValueError(f"--answer {value!r} expects ID=TEXT")
    return int(number), text


def _results(opts: AnswerOptions, open_ids: list[int]) -> AnswerQuestions:
    if opts.skip_all:
        if opts.answer or opts.skip:
            raise ValueError("--skip-all settles every question; drop --answer and --skip")
        return AnswerQuestions(
            expected_ids=open_ids,
            results=[QuestionResult(id=question_id, skip=True) for question_id in open_ids],
        )
    answers = [_id_and_text(value) for value in opts.answer or []]
    skips = opts.skip or []
    given = sorted([question_id for question_id, _ in answers] + skips)
    if given != sorted(open_ids):
        raise ValueError(
            f"every open question must be answered or skipped once; open: {open_ids}, "
            f"given: {given}"
        )
    return AnswerQuestions(
        expected_ids=open_ids,
        results=[
            *(QuestionResult(id=question_id, reply=text) for question_id, text in answers),
            *(QuestionResult(id=question_id, skip=True) for question_id in skips),
        ],
    )


def answer_questions(client: httpx.Client, opts: AnswerOptions) -> int:
    agent = opts.agent_id
    open_ids = [question.id for question in _open_questions(client, agent)]
    if not open_ids:
        print("No open questions.")
        return 0
    answers = _results(opts, open_ids)
    key = opts.operation_key
    if key is None:
        if opts.node_operation_id is None:
            raise ValueError("a new submission needs an operation id from the entry")
        key = node_operation_key(opts.node_operation_id)
        print(f"meiva agents: retry with --operation-key {key}", file=sys.stderr, flush=True)
    response = client.post(
        f"{_AGENTS}/{agent}/questions/answers",
        json={
            "operation_key": key,
            "answers": answers.model_dump(mode="json", exclude_unset=True),
        },
    )
    if response.status_code == 409:
        try:
            changed = QuestionsChanged.model_validate_json(response.content)
        except ValidationError:
            changed = None
        if changed is not None:
            latest = [question.id for question in changed.open]
            print(f"meiva agents: the open questions changed, nothing settled; open now: {latest}")
            return 1
    _ = response.raise_for_status()
    _ = QuestionAnswerReceipt.model_validate_json(response.content)
    print(f"settled {len(open_ids)} question(s)")
    return 0
