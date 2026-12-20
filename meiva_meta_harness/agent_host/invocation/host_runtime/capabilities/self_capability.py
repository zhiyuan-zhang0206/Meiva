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
    ClientInboxMessage,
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
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import write_label
from meiva_meta_harness.browser_http.external_mcp.client_inbox import ClientInbox, ClientScope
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
    client_claim: Callable[[ClientScope | None], QuestionClaim]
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

    def _claim(self, scope: ClientScope | None) -> QuestionClaim:
        return self._access.client_claim(scope)

    @staticmethod
    def _caller(caller: ExternalCaller) -> str:
        if caller.caller is None:
            raise PermissionError("A self operation requires a verified caller")
        return caller.caller

    @staticmethod
    def _scope(
        caller: ExternalCaller, caller_uuid: str, binding_id: str | None
    ) -> ClientScope | None:
        if caller.client_pairing is not None and caller.client_principal is not None:
            return ClientScope(caller_uuid, binding_id or "", caller.client_pairing)
        return None

    async def _require_available(self, caller_uuid: str, scope: ClientScope | None) -> None:
        if scope is None and not await self.has_mcp_inbox(caller_uuid):
            raise ValueError("This caller's own tools are available through its own runtime.")

    async def _client_inbox(
        self,
        caller: ExternalCaller,
        caller_uuid: str,
        *,
        binding_present: bool,
    ) -> ClientInbox | None:
        if not binding_present and caller.client_pairing is None:
            inbox = caller.client_inbox
            if inbox is not None and await inbox.selected(caller_uuid):
                raise PermissionError("The client inbox requires its current binding")
            return None
        if (
            caller.client_inbox is None
            or caller.client_principal is None
            or not caller.client_pairing
        ):
            raise PermissionError("The client inbox requires an authenticated pairing")
        return caller.client_inbox

    async def set_label(self, query: SetLabelQuery, caller: ExternalCaller) -> SetLabelResult:
        caller_uuid = self._caller(caller)
        scope = self._scope(caller, caller_uuid, query.binding_id)
        await self._require_available(caller_uuid, scope)
        agent = UUID(caller_uuid)
        claim = self._claim(scope)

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
        inbox = await self._client_inbox(
            caller,
            caller_uuid,
            binding_present="binding_id" in query.model_fields_set,
        )
        if inbox is not None:
            if query.binding_id is None or not query.binding_id.strip():
                raise ValueError("Expected non-empty string for 'binding_id'")
            if query.cascade_id is None or not query.cascade_id.strip():
                raise ValueError("Expected non-empty string for 'cascade_id'")
            scope = ClientScope(caller_uuid, query.binding_id, caller.client_pairing or "")
            items = await inbox.pull(
                scope, query.cascade_id, after_id=query.after_id, limit=query.limit
            )
            return InboxPageResult(
                agent_uuid=caller_uuid,
                messages=[ClientInboxMessage.model_validate(item) for item in items],
            )
        scope = self._scope(caller, caller_uuid, query.binding_id)
        await self._require_available(caller_uuid, scope)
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
        return InboxPageResult(
            agent_uuid=caller_uuid,
            messages=[HostInboxMessage.model_validate(item) for item in items],
        )

    async def ack_inbox(self, query: AckInboxQuery, caller: ExternalCaller) -> InboxAckResult:
        caller_uuid = self._caller(caller)
        inbox = await self._client_inbox(
            caller,
            caller_uuid,
            binding_present="binding_id" in query.model_fields_set,
        )
        if inbox is not None:
            if query.binding_id is None or not query.binding_id.strip():
                raise ValueError("Expected non-empty string for 'binding_id'")
            if query.cascade_id is None or not query.cascade_id.strip():
                raise ValueError("Expected non-empty string for 'cascade_id'")
            if len(query.inbox_ids) != 1:
                raise ValueError("Client inbox ACK requires exactly one integer inbox ID")
            scope = ClientScope(caller_uuid, query.binding_id, caller.client_pairing or "")
            result = await inbox.ack(
                scope, query.cascade_id, query.inbox_ids[0], receipt=query.receipt
            )
            return InboxAckResult.model_validate({"agent_uuid": caller_uuid, **dict(result)})
        if query.receipt is not None:
            raise ValueError("An admission receipt requires a paired inbox")
        scope = self._scope(caller, caller_uuid, query.binding_id)
        await self._require_available(caller_uuid, scope)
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
        inbox = await self._client_inbox(
            caller,
            caller_uuid,
            binding_present="binding_id" in query.model_fields_set,
        )
        if inbox is not None:
            expect = query.binding_id or ""
            if bool(expect) != (query.cascade_id is not None):
                raise ValueError("Publication expects both the binding and the Cascade")
            published = await inbox.publish(
                ClientScope(caller_uuid, expect, caller.client_pairing or ""),
                query.cascade_id,
                query.content,
                operation_key=query.operation_key,
                suggestions=tuple(query.suggestions or ()),
                inbox_id=query.inbox_id,
                receipt=query.receipt,
            )
            return DisplayToUserResult.model_validate(dict(published))
        if query.receipt is not None:
            raise ValueError("An admission receipt requires a paired inbox")
        scope = self._scope(caller, caller_uuid, query.binding_id)
        await self._require_available(caller_uuid, scope)
        host_inbox = self._access.inbox
        if host_inbox is None:
            raise RuntimeError("This host has no ordinary inbox")
        agent = UUID(caller_uuid)
        visible = visible_inline_content(query.content)
        if visible is None:
            raise ValueError("The publication requires visible content")
        key = query.operation_key or spawn_op_key(self._allocate_uuid, "mcp-display")

        def commit() -> dict[str, object]:
            with host_inbox.open(agent, write=True) as conn:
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
        scope = self._scope(caller, caller_uuid, query.binding_id)
        await self._require_available(caller_uuid, scope)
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
            self._claim(scope),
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
        scope = self._scope(caller, caller_uuid, query.binding_id)
        await self._require_available(caller_uuid, scope)
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        agent = UUID(caller_uuid)
        await asyncio.to_thread(questions.close, agent, query.question_id, self._claim(scope))
        self._notify(agent)
        return CloseQuestionResult(
            agent_alias=self._alias_for(agent),
            agent_uuid=caller_uuid,
            question_id=query.question_id,
            closed=True,
        )

    async def list_open_questions(
        self, query: ListOpenQuestionsQuery, caller: ExternalCaller
    ) -> OpenQuestionsResult:
        caller_uuid = self._caller(caller)
        scope = self._scope(caller, caller_uuid, query.binding_id)
        await self._require_available(caller_uuid, scope)
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        rows = await asyncio.to_thread(questions.read, UUID(caller_uuid), claim=self._claim(scope))
        return OpenQuestionsResult(
            agent_uuid=caller_uuid,
            questions=[OpenQuestionRow.model_validate(row.model_dump(mode="json")) for row in rows],
        )

    async def set_steps(self, query: SetStepsQuery, caller: ExternalCaller) -> StepsResult:
        caller_uuid = self._caller(caller)
        scope = self._scope(caller, caller_uuid, query.binding_id)
        await self._require_available(caller_uuid, scope)
        steps = self._access.steps
        if steps is None:
            raise RuntimeError("Steps are not configured on this host")
        agent = UUID(caller_uuid)
        snapshot = await asyncio.to_thread(
            steps.set, agent, query.steps, self._claim(scope), goal=query.goal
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
