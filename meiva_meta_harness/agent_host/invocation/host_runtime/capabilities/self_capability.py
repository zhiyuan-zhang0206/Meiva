# meiva:note
# The host side of the self/UI/inbox/user-delivery/question/steps capability family: the
# `SelfAccess` port the bridge supplies and the calls that act on the calling agent's own
# identity, label, inbox, user publications, questions and steps. The capability service and
# both transports share this one implementation; the service never imports the `/mcp` bridge or
# its interactions.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.api_contracts.conversation.ask import AskBatch, AskResult
from base.api_contracts.conversation.user_delivery import AgentStepsSnapshot, StepItemIn
from base.api_contracts.harness.values import OpenQuestion
from base.api_contracts.host.self_capability import (
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    CloseQuestionQuery,
    CloseQuestionResult,
    DisplayToUserQuery,
    DisplayToUserResult,
    GetInboxQuery,
    HostInboxMessage,
    InboxAckResult,
    InboxPageResult,
    ListOpenQuestionsQuery,
    OpenQuestionRow,
    OpenQuestionsResult,
    RegisterAgentResult,
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)
from base.api_contracts.web.submissions import REQUIRED_LABEL_ADAPTER
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import write_label
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError, OperationKey
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.to_user.delivery.inline import visible_inline_content
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import append_inline_publication

from .callers import ExternalCaller
from .peer import spawn_op_key

type QuestionClaim = Callable[[Connection], None]


class SelfInbox(Protocol):
    def open(self, agent: UUID, *, write: bool) -> AbstractContextManager[Connection]: ...

    def pull(
        self, agent: UUID, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]: ...

    def ack(self, agent: UUID, inbox_ids: Sequence[int]) -> int: ...


class SelfQuestions(Protocol):
    def read(
        self, agent: UUID, *, claim: QuestionClaim | None = None
    ) -> Sequence[OpenQuestion]: ...

    def ask(
        self, agent: UUID, body: AskBatch, key: OperationKey, authorize: QuestionClaim
    ) -> AskResult: ...

    def close(self, agent: UUID, question_id: int, authorize: QuestionClaim) -> None: ...


class SelfSteps(Protocol):
    def set(
        self,
        agent: UUID,
        items: Sequence[StepItemIn],
        authorize: QuestionClaim,
        *,
        goal: str | None = None,
    ) -> AgentStepsSnapshot: ...


@dataclass(frozen=True, slots=True)
class SelfAccess:
    writes: HostLocalWrites
    inbox: SelfInbox | None
    questions: SelfQuestions | None
    steps: SelfSteps | None
    record_free_check: QuestionClaim
    local_authorize: Callable[[str, UUID], None] | None = None
    pull_observed: Callable[[str, UUID, Sequence[int]], Awaitable[None]] | None = None
    publish_reply: Callable[[str, dict[str, object]], Awaitable[None]] | None = None
    notify: Callable[[UUID], None] | None = None


class SelfCapability:
    def __init__(
        self,
        access: SelfAccess,
        *,
        alias_for: Callable[[UUID], int | None],
        allocate_uuid: Callable[[], UUID],
        clock: Callable[[], datetime],
    ) -> None:
        self._access = access
        self._alias_for = alias_for
        self._allocate_uuid = allocate_uuid
        self._clock = clock

    @property
    def questions_available(self) -> bool:
        return self._access.questions is not None

    @property
    def steps_available(self) -> bool:
        return self._access.steps is not None

    async def register_agent(self, label: str) -> RegisterAgentResult:
        del label
        raise ValueError("Register this MCP identity with the user before connecting")

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        inbox = self._access.inbox
        if inbox is None:
            return False

        def check() -> bool:
            try:
                with inbox.open(UUID(agent_uuid), write=False):
                    return True
            except (NotCurrentHostError, PermissionError, ValueError):
                return False

        return await asyncio.to_thread(check)

    def _notify(self, agent: UUID) -> None:
        if self._access.notify is not None:
            self._access.notify(agent)

    @staticmethod
    def _caller(caller: ExternalCaller) -> str:
        if caller.caller is None:
            raise PermissionError("A self operation requires a verified caller")
        return caller.caller

    async def _authorization(self, caller: ExternalCaller, agent: UUID) -> QuestionClaim:
        client = caller.local_client_id
        if client is None:
            if not await self.has_mcp_inbox(str(agent)):
                raise ValueError("This caller's own tools are available through its own runtime.")
            return self._access.record_free_check
        authorize = self._access.local_authorize
        if authorize is None:
            raise PermissionError("Local Bridged Agent authorization is unavailable")

        def check(_conn: Connection) -> None:
            authorize(client, agent)

        return check

    async def apply_claim_label(self, agent: UUID, label: str) -> None:
        checked = REQUIRED_LABEL_ADAPTER.validate_python(label)

        def update() -> None:
            with self._access.writes.local_turn_transaction(agent, write=True) as (conn, state):
                if not state.writable:
                    raise NotCurrentHostError("Labels require the current writable Home")
                _ = write_label(conn, checked)

        await asyncio.to_thread(update)
        self._notify(agent)

    async def set_label(self, query: SetLabelQuery, caller: ExternalCaller) -> SetLabelResult:
        caller_uuid = self._caller(caller)
        agent = UUID(caller_uuid)
        claim = await self._authorization(caller, agent)

        def update() -> str | None:
            with self._access.writes.local_turn_transaction(agent, write=True) as (conn, state):
                if not state.writable:
                    raise NotCurrentHostError("Labels require the current writable Home")
                claim(conn)
                return write_label(conn, query.label.strip())

        shown = await asyncio.to_thread(update)
        self._notify(agent)
        return SetLabelResult(
            agent_alias=self._alias_for(agent), agent_uuid=caller_uuid, label=shown
        )

    async def get_inbox(self, query: GetInboxQuery, caller: ExternalCaller) -> InboxPageResult:
        caller_uuid = self._caller(caller)
        host_inbox = self._access.inbox
        if host_inbox is None:
            raise RuntimeError("This host has no ordinary inbox")
        items = await asyncio.to_thread(
            host_inbox.pull,
            UUID(caller_uuid),
            unread_only=query.unread_only,
            after_id=query.after_id,
            limit=query.limit,
        )
        messages = [HostInboxMessage.model_validate(item) for item in items]
        if (
            caller.cloud_client_id is not None
            and messages
            and self._access.pull_observed is not None
        ):
            await self._access.pull_observed(
                caller.cloud_client_id, UUID(caller_uuid), tuple(item.id for item in messages)
            )
        return InboxPageResult(agent_uuid=caller_uuid, messages=messages)

    async def ack_inbox(self, query: AckInboxQuery, caller: ExternalCaller) -> InboxAckResult:
        caller_uuid = self._caller(caller)
        host_inbox = self._access.inbox
        if host_inbox is None:
            raise RuntimeError("This host has no ordinary inbox")
        acked = await asyncio.to_thread(host_inbox.ack, UUID(caller_uuid), query.inbox_ids)
        if acked:
            self._notify(UUID(caller_uuid))
        return InboxAckResult(agent_uuid=caller_uuid, acked=acked)

    async def display_to_user(
        self, query: DisplayToUserQuery, caller: ExternalCaller
    ) -> DisplayToUserResult:
        caller_uuid = self._caller(caller)
        agent = UUID(caller_uuid)
        claim = await self._authorization(caller, agent)
        visible = visible_inline_content(query.content)
        if visible is None:
            raise ValueError("The publication requires visible content")
        key = query.operation_key or spawn_op_key(self._allocate_uuid, "mcp-display")

        def commit() -> dict[str, object]:
            with self._access.writes.local_turn_transaction(agent, write=True) as (conn, state):
                if not state.writable:
                    raise NotCurrentHostError("Publications require the current writable Home")
                claim(conn)
                if (
                    query.inbox_id is not None
                    and read_inbound_fact(conn, agent, query.inbox_id) is None
                ):
                    raise ValueError("Publication inbox reference is unavailable")
                item = append_inline_publication(
                    conn,
                    key,
                    visible,
                    created_at=self._clock(),
                    suggestions=tuple(query.suggestions or ()),
                )
            return {
                "id": item.id,
                "display_id": item.id,
                "agent_uuid": caller_uuid,
                "agent_alias": self._alias_for(agent),
                "inbox_id": query.inbox_id,
                "content": item.content,
                "suggestions": list(item.suggestions),
                "operation_key": key,
                "created_at": item.created_at.isoformat(),
                "read_at": None,
            }

        wire = await asyncio.to_thread(commit)
        if self._access.publish_reply is not None:
            await self._access.publish_reply(caller_uuid, wire)
        self._notify(agent)
        return DisplayToUserResult.model_validate(wire)

    async def ask(self, query: AskQuery, caller: ExternalCaller) -> AskQuestionsResult:
        caller_uuid = self._caller(caller)
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        agent = UUID(caller_uuid)
        key = query.operation_key or spawn_op_key(self._allocate_uuid, "mcp-ask")
        result = await asyncio.to_thread(
            questions.ask,
            agent,
            query.batch(),
            OperationKey(key),
            await self._authorization(caller, agent),
        )
        self._notify(agent)
        return AskQuestionsResult(
            agent_alias=self._alias_for(agent),
            agent_uuid=caller_uuid,
            question_ids=result.ids,
            operation_key=key,
        )

    async def close_question(
        self, query: CloseQuestionQuery, caller: ExternalCaller
    ) -> CloseQuestionResult:
        caller_uuid = self._caller(caller)
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        agent = UUID(caller_uuid)
        claim = await self._authorization(caller, agent)
        await asyncio.to_thread(questions.close, agent, query.question_id, claim)
        self._notify(agent)
        return CloseQuestionResult(
            agent_alias=self._alias_for(agent),
            agent_uuid=caller_uuid,
            question_id=query.question_id,
            closed=True,
        )

    async def list_open_questions(
        self, _query: ListOpenQuestionsQuery, caller: ExternalCaller
    ) -> OpenQuestionsResult:
        caller_uuid = self._caller(caller)
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        agent = UUID(caller_uuid)
        claim = await self._authorization(caller, agent)
        rows = await asyncio.to_thread(questions.read, agent, claim=claim)
        return OpenQuestionsResult(
            agent_uuid=caller_uuid,
            questions=[OpenQuestionRow.model_validate(row.model_dump(mode="json")) for row in rows],
        )

    async def set_steps(self, query: SetStepsQuery, caller: ExternalCaller) -> StepsResult:
        caller_uuid = self._caller(caller)
        steps = self._access.steps
        if steps is None:
            raise RuntimeError("Steps are not configured on this host")
        agent = UUID(caller_uuid)
        snapshot = await asyncio.to_thread(
            steps.set, agent, query.steps, await self._authorization(caller, agent), goal=query.goal
        )
        return StepsResult.model_validate(
            {
                "agent_alias": self._alias_for(agent),
                "agent_uuid": caller_uuid,
                **snapshot.model_dump(mode="json"),
            }
        )

    async def ask_user(
        self,
        agent: UUID,
        body: AskBatch,
        operation_key: str,
        authorize: QuestionClaim,
    ) -> list[int]:
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        asked = await asyncio.to_thread(
            questions.ask, agent, body, OperationKey(operation_key), authorize
        )
        self._notify(agent)
        return asked.ids

    async def close_user_question(
        self, agent: UUID, question_id: int, authorize: QuestionClaim
    ) -> None:
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        await asyncio.to_thread(questions.close, agent, question_id, authorize)
        self._notify(agent)

    async def apply_steps(
        self,
        agent: UUID,
        items: Sequence[StepItemIn],
        goal: str | None,
        authorize: QuestionClaim,
    ) -> AgentStepsSnapshot:
        steps = self._access.steps
        if steps is None:
            raise RuntimeError("Steps are not configured on this host")
        return await asyncio.to_thread(steps.set, agent, items, authorize, goal=goal)
