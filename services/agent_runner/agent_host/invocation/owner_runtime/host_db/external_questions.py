from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final

from pydantic import AwareDatetime, TypeAdapter

from base.agents.inbox.owner_write import OperationKey, OperationKeyConflictError
from base.agents.questions.model import OpenQuestion
from base.api_contracts.ask import AnswerQuestions, AskBatch, AskResult, QuestionResult
from base.api_contracts.question import (
    ChoiceQuestion,
    QuestionSpec,
    answer_reply,
    parse_numbered_answer,
    validate_answer,
)
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from base.host.boundary.untyped import object_of, object_sequence

MAX_OPEN_EXTERNAL_QUESTIONS: Final[int] = 32

_IDS: Final = TypeAdapter(list[int])
_INBOX_ID: Final = TypeAdapter(int)
_QUESTION_SPEC: Final = TypeAdapter[QuestionSpec](QuestionSpec)


class ExternalPendingQuestion(OpenQuestion):
    created_at: AwareDatetime


def _receipt(
    conn: sqlite3.Connection, agent_uuid: str, action: str, operation_key: str, digest: str
) -> str | None:
    row = object_of(
        conn.execute(
            """
            SELECT digest, result_json
            FROM external_question_operations
            WHERE agent_uuid = ? AND action = ? AND operation_key = ?
            """,
            (agent_uuid, action, operation_key),
        ).fetchone
    )
    match row:
        case None:
            return None
        case (str() as actual, str() as result_json) if actual == digest:
            return result_json
        case _:
            raise OperationKeyConflictError("Operation key identifies a different question request")


def _record_receipt(
    conn: sqlite3.Connection,
    agent_uuid: str,
    action: str,
    operation_key: str,
    digest: str,
    result: bytes,
) -> None:
    _ = conn.execute(
        """
        INSERT INTO external_question_operations (
            agent_uuid, action, operation_key, digest, result_json
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (agent_uuid, action, operation_key, digest, result.decode()),
    )


def _resolve_question(
    question: ExternalPendingQuestion, result: QuestionResult
) -> tuple[str, str, str | None]:
    if result.skip:
        return "Skipped by the user.", "skipped", None
    answer = (
        validate_answer(question.question, result.answer)
        if result.answer is not None
        else parse_numbered_answer(question.question, result.reply or "")
    )
    return answer_reply(question.question, answer), "answered", answer.model_dump_json()


def list_open_questions(conn: sqlite3.Connection, agent_uuid: str) -> list[ExternalPendingQuestion]:
    rows = object_sequence(
        conn.execute(
            """
            SELECT id, title, content, question_json, created_at
            FROM external_agent_questions
            WHERE agent_uuid = ? AND resolution IS NULL
            ORDER BY id ASC
            """,
            (agent_uuid,),
        ).fetchall()
    )
    questions: list[ExternalPendingQuestion] = []
    for raw in rows:
        match raw:
            case (
                int() as qid,
                str() as title,
                str() | None as content,
                str() as question_json,
                str() as created_at,
            ) if not isinstance(qid, bool):
                questions.append(
                    ExternalPendingQuestion.model_validate(
                        {
                            "id": qid,
                            "title": title,
                            "content": content,
                            "question": object_of(json.loads, question_json),
                            "created_at": created_at,
                        }
                    )
                )
            case _:
                raise TypeError("expected external_agent_questions row tuple")
    return questions


def ask_questions(
    conn: sqlite3.Connection,
    *,
    agent_uuid: str,
    body: AskBatch,
    operation_key: str,
    now: datetime,
) -> AskResult:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if any(
        isinstance(item.question, ChoiceQuestion) and item.question.allow_other
        for item in body.questions
    ):
        raise ValueError("Every question has a Note; Other is not an option")
    op_key = OperationKey(operation_key).value
    digest = body_digest(canonical_json(body.model_dump(mode="json")))
    previous = _receipt(conn, agent_uuid, "ask", op_key, digest)
    if previous is not None:
        return AskResult(ids=_IDS.validate_json(previous))
    if (
        len(list_open_questions(conn, agent_uuid)) + len(body.questions)
        > MAX_OPEN_EXTERNAL_QUESTIONS
    ):
        raise ValueError("Too many open questions")

    created_at_iso = now.astimezone(UTC).isoformat().replace("+00:00", "Z")
    ids: list[int] = []
    for item in body.questions:
        question_json = _QUESTION_SPEC.dump_json(item.question).decode()
        cursor = conn.execute(
            """
            INSERT INTO external_agent_questions (
                agent_uuid, title, content, question_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (agent_uuid, item.title, item.content, question_json, created_at_iso),
        )
        identifier = cursor.lastrowid
        if identifier is None:
            raise RuntimeError("External question did not receive an id")
        ids.append(int(identifier))
    _record_receipt(conn, agent_uuid, "ask", op_key, digest, _IDS.dump_json(ids))
    return AskResult(ids=ids)


def close_question(
    conn: sqlite3.Connection,
    *,
    agent_uuid: str,
    question_id: int,
    now: str,
) -> None:
    row = object_of(
        conn.execute(
            """
            SELECT resolution
            FROM external_agent_questions
            WHERE agent_uuid = ? AND id = ?
            """,
            (agent_uuid, question_id),
        ).fetchone
    )
    match row:
        case None:
            raise KeyError(question_id)
        case ("withdrawn",):
            return
        case (None,):
            _ = conn.execute(
                """
                UPDATE external_agent_questions
                SET resolution = 'withdrawn', resolved_at = ?
                WHERE id = ? AND agent_uuid = ? AND resolution IS NULL
                """,
                (now, question_id, agent_uuid),
            )
        case (str(),):
            raise OperationKeyConflictError("The user has already resolved this question")
        case _:
            raise TypeError("expected resolution column tuple")


def answer_questions(
    conn: sqlite3.Connection,
    *,
    agent_uuid: str,
    body: AnswerQuestions,
    operation_key: str,
    enqueue_reply: Callable[[str, str], tuple[int, bool]],
    now: str,
) -> tuple[int, bool] | list[ExternalPendingQuestion]:
    op_key = OperationKey(operation_key).value
    ordered = sorted(body.results, key=lambda item: item.id)
    digest = body_digest(
        canonical_json({"results": [item.model_dump(mode="json") for item in ordered]})
    )
    previous = _receipt(conn, agent_uuid, "answer", op_key, digest)
    if previous is not None:
        return _INBOX_ID.validate_json(previous), False

    open_questions = list_open_questions(conn, agent_uuid)
    if [item.id for item in open_questions] != [item.id for item in ordered]:
        return open_questions

    resolved_items: list[tuple[int, str, str | None]] = []
    blocks: list[str] = []
    for question, result in zip(open_questions, ordered, strict=True):
        reply, resolution, answer_json = _resolve_question(question, result)
        resolved_items.append((question.id, resolution, answer_json))
        blocks.append(f'Re: question #{question.id} "{question.title}"\n\n{reply}')

    existing_inbox = object_of(
        conn.execute(
            """
            SELECT 1
            FROM external_agent_inbox
            WHERE agent_uuid = ? AND operation_key = ?
            """,
            (agent_uuid, op_key),
        ).fetchone
    )
    if existing_inbox is not None:
        raise OperationKeyConflictError("Question response key already identifies an inbox item")

    for question_id, resolution, answer_json in resolved_items:
        _ = conn.execute(
            """
            UPDATE external_agent_questions
            SET resolution = ?, answer_json = ?, resolved_at = ?
            WHERE id = ? AND agent_uuid = ? AND resolution IS NULL
            """,
            (resolution, answer_json, now, question_id, agent_uuid),
        )

    inbox_id, inserted = enqueue_reply("\n\n".join(blocks), op_key)
    if not inserted:
        raise OperationKeyConflictError("Question response key already identifies an inbox item")
    _record_receipt(conn, agent_uuid, "answer", op_key, digest, _INBOX_ID.dump_json(inbox_id))
    return inbox_id, True
