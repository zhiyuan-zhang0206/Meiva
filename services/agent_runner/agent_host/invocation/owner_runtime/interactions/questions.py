import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from uuid import UUID

from pydantic import AwareDatetime, TypeAdapter

from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OperationKeyConflictError,
    OriginPrincipal,
)
from base.agents.questions.model import OpenQuestion
from base.api_contracts.ask import AnswerQuestions, AskBatch, AskResult, QuestionResult
from base.api_contracts.question import (
    ChoiceQuestion,
    answer_reply,
    parse_numbered_answer,
    validate_answer,
)
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.owner_local import (
    OwnerLocalWrites,
    OwnerScopeCheck,
)

from .operator_contracts import OperatorAgentTarget, OperatorAnswerQuestions, operator_json

_MAX_OPEN = 32
_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    generation INTEGER NOT NULL,
    item TEXT NOT NULL,
    resolution TEXT CHECK (resolution IN ('answered', 'skipped', 'withdrawn')),
    answer TEXT
) STRICT
"""
_OPERATIONS = """
CREATE TABLE IF NOT EXISTS host_question_operations (
    generation INTEGER NOT NULL,
    action TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    digest TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (generation, action, operation_key)
) STRICT, WITHOUT ROWID
"""


type QuestionClaimCheck = Callable[[Connection, int], None]


class PendingQuestion(OpenQuestion):
    created_at: AwareDatetime


@dataclass(frozen=True, slots=True)
class ResolvedQuestions:
    inbox_id: int
    inserted: bool


_IDS = TypeAdapter(list[int])
_INBOX_ID = TypeAdapter(int)


def _open(conn: Connection, generation: int) -> list[PendingQuestion]:
    table = object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_questions'"
        ).fetchone
    )
    if table is None:
        return []
    rows = object_sequence(
        conn.execute(
            "SELECT item FROM host_questions WHERE generation=? AND resolution IS NULL ORDER BY id",
            (generation,),
        ).fetchall()
    )
    return [PendingQuestion.model_validate_json(_text_column(row)) for row in rows]


def _text_column(row: object) -> str:
    match row:
        case (str() as value,):
            return value
        case _:
            raise ValueError("Invalid persisted Owner question")


def _receipt(
    conn: Connection, generation: int, action: str, key: OperationKey, digest: str
) -> str | None:
    row = object_of(
        conn.execute(
            "SELECT digest, result FROM host_question_operations "
            "WHERE generation=? AND action=? AND operation_key=?",
            (generation, action, key.value),
        ).fetchone
    )
    match row:
        case None:
            return None
        case (str() as actual, str() as result) if actual == digest:
            return result
        case _:
            raise OperationKeyConflictError("Operation key identifies a different question request")


def _record(
    conn: Connection, generation: int, action: str, key: OperationKey, digest: str, result: bytes
) -> None:
    _ = conn.execute(
        "INSERT INTO host_question_operations "
        "(generation, action, operation_key, digest, result) VALUES (?, ?, ?, ?, ?)",
        (generation, action, key.value, digest, result.decode()),
    )


def _resolve(question: PendingQuestion, result: QuestionResult) -> tuple[str, str, str | None]:
    if result.skip:
        return "Skipped by the user.", "skipped", None
    answer = (
        validate_answer(question.question, result.answer)
        if result.answer is not None
        else parse_numbered_answer(question.question, result.reply or "")
    )
    return answer_reply(question.question, answer), "answered", answer.model_dump_json()


@dataclass(frozen=True, slots=True)
class OwnerQuestions:
    writes: OwnerLocalWrites
    now: Callable[[], datetime]

    def read(self, agent: UUID, authorize: OwnerScopeCheck | None = None) -> list[PendingQuestion]:
        with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
            conn,
            state,
        ):
            return _open(conn, state.placement.generation)

    def ask(
        self, agent: UUID, body: AskBatch, key: OperationKey, authorize: QuestionClaimCheck
    ) -> AskResult:
        if any(
            isinstance(item.question, ChoiceQuestion) and item.question.allow_other
            for item in body.questions
        ):
            raise ValueError("Every question has a Note; Other is not an option")
        digest = body_digest(canonical_json(body.model_dump(mode="json")))
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            generation = state.placement.generation
            if not state.writable:
                raise NotCurrentHostError("Questions require the current writable Owner")
            authorize(conn, generation)
            _ = migrate_agent_db(conn)
            _ = conn.execute(_SCHEMA)
            _ = conn.execute(_OPERATIONS)
            previous = _receipt(conn, generation, "ask", key, digest)
            if previous is not None:
                return AskResult(ids=_IDS.validate_json(previous))
            if len(_open(conn, generation)) + len(body.questions) > _MAX_OPEN:
                raise ValueError("Too many open questions")
            ids: list[int] = []
            created_at = self.now()
            for item in body.questions:
                insert = conn.execute(
                    "INSERT INTO host_questions(generation, item) VALUES(?, '')", (generation,)
                )
                identifier = insert.lastrowid
                if identifier is None:
                    raise RuntimeError("Owner question did not receive an id")
                question = PendingQuestion(
                    id=identifier,
                    created_at=created_at,
                    title=item.title,
                    content=item.content,
                    question=item.question,
                )
                _ = conn.execute(
                    "UPDATE host_questions SET item=? WHERE id=?",
                    (question.model_dump_json(), identifier),
                )
                ids.append(identifier)
            _record(conn, generation, "ask", key, digest, _IDS.dump_json(ids))
            return AskResult(ids=ids)

    def close(self, agent: UUID, question_id: int, authorize: QuestionClaimCheck) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            generation = state.placement.generation
            if not state.writable:
                raise NotCurrentHostError("Questions require the current writable Owner")
            authorize(conn, generation)
            if not any(item.id == question_id for item in _open(conn, generation)):
                row = (
                    object_of(
                        conn.execute(
                            "SELECT resolution FROM host_questions WHERE generation=? AND id=?",
                            (generation, question_id),
                        ).fetchone
                    )
                    if object_of(
                        conn.execute(
                            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_questions'"
                        ).fetchone
                    )
                    is not None
                    else None
                )
                if row == ("withdrawn",):
                    return
                if row is None:
                    raise KeyError(question_id)
                raise OperationKeyConflictError("The user has already resolved this question")
            _ = conn.execute(
                "UPDATE host_questions SET resolution='withdrawn' WHERE id=?", (question_id,)
            )

    def answer(
        self,
        agent: UUID,
        body: AnswerQuestions,
        key: OperationKey,
        principal: OriginPrincipal,
        authorize: OwnerScopeCheck,
    ) -> ResolvedQuestions | list[PendingQuestion]:
        ordered = sorted(body.results, key=lambda item: item.id)
        digest = body_digest(
            canonical_json({"results": [item.model_dump(mode="json") for item in ordered]})
        )
        with self.writes.local_turn_transaction(agent, write=True, authorize=authorize) as (
            conn,
            state,
        ):
            generation = state.placement.generation
            if not state.writable:
                raise NotCurrentHostError("Question answers require the current writable Owner")
            _ = migrate_agent_db(conn)
            _ = conn.execute(_OPERATIONS)
            previous = _receipt(conn, generation, "answer", key, digest)
            if previous is not None:
                inbox_id = _INBOX_ID.validate_json(previous)
            else:
                open_questions = _open(conn, generation)
                if [item.id for item in open_questions] != [item.id for item in ordered]:
                    return open_questions
                blocks: list[str] = []
                for question, result in zip(open_questions, ordered, strict=True):
                    reply, resolution, answer = _resolve(question, result)
                    _ = conn.execute(
                        "UPDATE host_questions SET resolution=?, answer=? WHERE id=?",
                        (resolution, answer, question.id),
                    )
                    blocks.append(f'Re: question #{question.id} "{question.title}"\n\n{reply}')
                request = InboundRequest(
                    agent, generation, principal, key, "chat", "\n\n".join(blocks)
                )
                accepted = self.writes.stage_inbound(conn, request, target=agent)
                if not accepted.inserted:
                    raise OperationKeyConflictError(
                        "Question response key already identifies an inbox item"
                    )
                inbox_id = accepted.receipt.inbox_id
                _record(conn, generation, "answer", key, digest, _INBOX_ID.dump_json(inbox_id))
        self.writes.waker.wake(agent)
        return ResolvedQuestions(inbox_id, inserted=previous is None)


async def apply_operator_questions(
    questions: OwnerQuestions | None,
    local_principal: OriginPrincipal,
    require_agent: Callable[[UUID], UUID],
    on_changed: Callable[[UUID, int], None],
    *,
    action: str,
    agent: UUID,
    generation: int,
    body: bytes,
    authorize: OwnerScopeCheck,
) -> tuple[int, bytes, str]:
    query = (
        OperatorAgentTarget.model_validate_json(body)
        if action == "questions"
        else OperatorAnswerQuestions.model_validate_json(body)
    )
    if query.agent != agent:
        raise ValueError("operator questions target a different Agent")
    if questions is None:
        return operator_json(404, {"error": "questions are unavailable"})
    _ = require_agent(agent)
    if isinstance(query, OperatorAnswerQuestions):
        answer = await asyncio.to_thread(
            questions.answer,
            agent,
            query.answers,
            OperationKey(query.operation_key),
            local_principal,
            authorize,
        )
        if isinstance(answer, ResolvedQuestions):
            if answer.inserted:
                on_changed(agent, generation)
            return operator_json(
                200,
                {
                    "agent": str(agent),
                    "generation": generation,
                    "operation_key": query.operation_key,
                    "inbox_id": answer.inbox_id,
                },
            )
        return operator_json(
            409,
            {
                "code": "questions_changed",
                "open": [item.model_dump(mode="json") for item in answer],
            },
        )
    open_questions = await asyncio.to_thread(questions.read, agent, authorize)
    return operator_json(200, {"open": [item.model_dump(mode="json") for item in open_questions]})
