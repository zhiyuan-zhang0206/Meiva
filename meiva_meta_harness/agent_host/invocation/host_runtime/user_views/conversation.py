from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.live_chat import ConversationStreamUnavailableError
from base.api_contracts.conversation.timeline_v4 import QuestionsStepsFrame, RunStateFrame
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.domain.inbox.host_write import (
    NotCurrentHostError,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.to_user.questions import open_question_ids
from meiva_meta_harness.domain.to_user.steps.host_store import read_agent_steps

from .agent_directory import AmbiguousAgentAliasError, DirectoryUnavailableError
from .live_chat import ConversationReplay, ConversationStreams
from .scope import local_host_scope

_STORE = TimelineStoreV4()


class LocalConversation:
    def __init__(
        self,
        writes: HostLocalWrites,
        streams: ConversationStreams,
        resolve_alias: Callable[[int], Awaitable[UUID | None]],
        read_run: Callable[[UUID, Connection], RunStateFrame],
    ) -> None:
        self.writes = writes
        self.streams = streams
        self.resolve_alias = resolve_alias
        self.read_run = read_run
        self.host = writes.node.local_node

    async def agent(self, address: UUID | int) -> UUID:
        try:
            agent = await self.resolve_alias(address) if isinstance(address, int) else address
        except AmbiguousAgentAliasError as exc:
            raise ConversationStreamUnavailableError(409) from exc
        except DirectoryUnavailableError as exc:
            raise ConversationStreamUnavailableError(503) from exc
        if agent is None:
            raise ConversationStreamUnavailableError(404)
        return agent

    @asynccontextmanager
    async def open(
        self, address: UUID | int, after_rev: int | None = None
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        agent = await self.agent(address)
        async with self.open_local(agent, after_rev=after_rev) as frames:
            yield frames

    @asynccontextmanager
    async def open_local(
        self, agent: UUID, after_rev: int | None = None
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        def authorize() -> None:
            try:
                with self.writes.local_turn_transaction(
                    agent, write=False, authorize=local_host_scope(self.host)
                ):
                    pass
            except NotCurrentHostError as exc:
                raise ConversationStreamUnavailableError(409) from exc
            except (PrincipalNotAuthorizedError, KeyError) as exc:
                raise ConversationStreamUnavailableError(404) from exc

        def read_replay(cursor: int) -> ConversationReplay:
            with self.writes.local_turn_transaction(
                agent, write=False, authorize=local_host_scope(self.host)
            ) as (conn, _):
                return ConversationReplay(
                    _STORE.read_changes_since(conn, cursor),
                    (
                        self.read_run(agent, conn),
                        QuestionsStepsFrame(
                            open_question_ids=open_question_ids(conn),
                            steps_updated_at=read_agent_steps(conn).updated_at,
                        ),
                    ),
                )

        try:
            async with self.streams.subscribe(
                agent,
                partial(asyncio.to_thread, authorize),
                after_rev=after_rev,
                read_replay=lambda cursor: asyncio.to_thread(read_replay, cursor),
            ) as frames:
                yield frames
        except ConversationStreamUnavailableError:
            raise
        except ConnectionError as exc:
            raise ConversationStreamUnavailableError(503) from exc
