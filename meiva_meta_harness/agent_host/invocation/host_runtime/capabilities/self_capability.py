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
from functools import partial
from sqlite3 import Connection
from typing import Protocol
from uuid import UUID

from base.agents.messages.reply_intent import visible_inline_content
from base.api_contracts.conversation.ask import AskBatch, AskResult
from base.api_contracts.conversation.user_delivery import AgentStepsSnapshot, StepItemIn
from base.api_contracts.harness.arp.jsonl import CallUsage
from base.api_contracts.harness.values import OpenQuestion
from base.api_contracts.host.self_capability import (
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    ClaimAliasQuery,
    ClaimAliasResult,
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
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import write_label
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import book_model_calls
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError, OperationKey
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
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
    bridge_inbox: SelfInbox | None = None
    require_claimed: Callable[[UUID], None] | None = None
    publish_reply: Callable[[str, dict[str, object]], Awaitable[None]] | None = None
    notify: Callable[[UUID], None] | None = None
    claim_alias: Callable[[UUID], Awaitable[int]] | None = None


def _identified_at_entry(_conn: Connection) -> None:
    """The SDK socket identified this Agent; external callers bring their own claim."""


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
        if not caller.local:
            if not await self.has_mcp_inbox(str(agent)):
                raise ValueError("This caller's own tools are available through its own runtime.")
            require_cloud = partial(self._access.writes.require_runner, agent, Runner.CLOUD)
            return lambda _conn: require_cloud()
        require = self._access.require_claimed
        if require is None:
            raise PermissionError("Claimed sessions are unavailable on this host")

        def check(_conn: Connection) -> None:
            require(agent)

        return check

    def _inbox(self, caller: ExternalCaller) -> SelfInbox:
        inbox = self._access.bridge_inbox if caller.local else self._access.inbox
        if inbox is None:
            raise RuntimeError("This host has no ordinary inbox")
        return inbox

    async def set_label(self, query: SetLabelQuery, caller: ExternalCaller) -> SetLabelResult:
        caller_uuid = self._caller(caller)
        agent = UUID(caller_uuid)
        claim = await self._authorization(caller, agent)

        def update() -> str | None:
            with self._access.writes.local_turn_transaction(agent, write=True) as (conn, _):
                claim(conn)
                return write_label(conn, query.label.strip())

        shown = await asyncio.to_thread(update)
        self._notify(agent)
        return SetLabelResult(
            agent_alias=self._alias_for(agent), agent_uuid=caller_uuid, label=shown
        )

    async def claim_alias(self, agent: UUID) -> int:
        """The alias of `agent`; claims one with every host when it has none."""
        if self._access.claim_alias is None:
            raise RuntimeError("Aliases are not configured on this host")
        alias = await self._access.claim_alias(agent)
        self._notify(agent)
        return alias

    async def claim_alias_mcp(
        self, query: ClaimAliasQuery, caller: ExternalCaller
    ) -> ClaimAliasResult:
        del query
        caller_uuid = self._caller(caller)
        agent = UUID(caller_uuid)
        claim = await self._authorization(caller, agent)

        def check() -> None:
            with self._access.writes.local_turn_transaction(agent, write=True) as (conn, _):
                claim(conn)

        await asyncio.to_thread(check)
        return ClaimAliasResult(agent_uuid=caller_uuid, agent_alias=await self.claim_alias(agent))

    async def get_inbox(self, query: GetInboxQuery, caller: ExternalCaller) -> InboxPageResult:
        caller_uuid = self._caller(caller)
        items = await asyncio.to_thread(
            self._inbox(caller).pull,
            UUID(caller_uuid),
            unread_only=query.unread_only,
            after_id=query.after_id,
            limit=query.limit,
        )
        messages = [HostInboxMessage.model_validate(item) for item in items]
        return InboxPageResult(agent_uuid=caller_uuid, messages=messages)

    async def ack_inbox(self, query: AckInboxQuery, caller: ExternalCaller) -> InboxAckResult:
        caller_uuid = self._caller(caller)
        acked = await asyncio.to_thread(self._inbox(caller).ack, UUID(caller_uuid), query.inbox_ids)
        if acked:
            self._notify(UUID(caller_uuid))
        return InboxAckResult(agent_uuid=caller_uuid, acked=acked)

    async def display_to_user(
        self, query: DisplayToUserQuery, caller: ExternalCaller
    ) -> DisplayToUserResult:
        agent = UUID(self._caller(caller))
        return await self._publish(
            agent,
            query.content,
            query.operation_key or spawn_op_key(self._allocate_uuid, "mcp-display"),
            await self._authorization(caller, agent),
            inbox_id=query.inbox_id,
            suggestions=tuple(query.suggestions or ()),
        )

    async def publish_to_user(self, agent: UUID, content: str, operation_key: str) -> None:
        _ = await self._publish(agent, content, operation_key, _identified_at_entry)

    async def _publish(
        self,
        agent: UUID,
        content: str,
        key: str,
        claim: Callable[[Connection], None],
        *,
        inbox_id: int | None = None,
        suggestions: tuple[str, ...] = (),
    ) -> DisplayToUserResult:
        visible = visible_inline_content(content)
        if visible is None:
            raise ValueError("The publication requires visible content")

        def commit() -> dict[str, object]:
            with self._access.writes.local_turn_transaction(agent, write=True) as (conn, _):
                claim(conn)
                if inbox_id is not None and read_inbound_fact(conn, agent, inbox_id) is None:
                    raise ValueError("Publication inbox reference is unavailable")
                item = append_inline_publication(
                    conn,
                    key,
                    visible,
                    created_at=self._clock(),
                    suggestions=suggestions,
                )
            return {
                "id": item.id,
                "display_id": item.id,
                "agent_uuid": str(agent),
                "agent_alias": self._alias_for(agent),
                "inbox_id": inbox_id,
                "content": item.content,
                "suggestions": list(item.suggestions),
                "operation_key": key,
                "created_at": item.created_at.isoformat(),
                "read_at": None,
            }

        wire = await asyncio.to_thread(commit)
        if self._access.publish_reply is not None:
            await self._access.publish_reply(str(agent), wire)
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
        self._notify(agent)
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
    ) -> list[int]:
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        asked = await asyncio.to_thread(
            questions.ask, agent, body, OperationKey(operation_key), _identified_at_entry
        )
        self._notify(agent)
        return asked.ids

    async def close_user_question(self, agent: UUID, question_id: int) -> None:
        questions = self._access.questions
        if questions is None:
            raise RuntimeError("Questions are not configured on this host")
        await asyncio.to_thread(questions.close, agent, question_id, _identified_at_entry)
        self._notify(agent)

    async def record_model_call(self, agent: UUID, call: CallUsage) -> None:
        await asyncio.to_thread(book_model_calls, self._access.writes, agent, (call,))

    async def apply_steps(
        self,
        agent: UUID,
        items: Sequence[StepItemIn],
        goal: str | None,
    ) -> AgentStepsSnapshot:
        steps = self._access.steps
        if steps is None:
            raise RuntimeError("Steps are not configured on this host")
        snapshot = await asyncio.to_thread(steps.set, agent, items, _identified_at_entry, goal=goal)
        self._notify(agent)
        return snapshot
