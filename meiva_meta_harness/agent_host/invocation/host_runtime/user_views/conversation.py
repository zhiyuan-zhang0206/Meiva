from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from uuid import UUID

from base.api_contracts.conversation.live_chat import (
    ConversationDraft,
    ConversationStreamUnavailableError,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.domain.inbox.host_write import (
    NotCurrentHostError,
    PrincipalNotAuthorizedError,
)

from .agent_directory import AmbiguousAgentAliasError, DirectoryUnavailableError
from .live_chat import ConversationStreams
from .scope import local_host_scope


class LocalConversation:
    def __init__(
        self,
        writes: HostLocalWrites,
        streams: ConversationStreams,
        resolve_alias: Callable[[int], Awaitable[UUID | None]],
        read_draft: Callable[[UUID], ConversationDraft | None],
    ) -> None:
        self.writes = writes
        self.streams = streams
        self.resolve_alias = resolve_alias
        self.read_draft = read_draft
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
    async def open(self, address: UUID | int) -> AsyncGenerator[AsyncIterator[bytes]]:
        agent = await self.agent(address)
        async with self.open_local(agent) as frames:
            yield frames

    @asynccontextmanager
    async def open_local(self, agent: UUID) -> AsyncGenerator[AsyncIterator[bytes]]:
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

        try:
            async with self.streams.subscribe(
                agent, partial(asyncio.to_thread, authorize), partial(self.read_draft, agent)
            ) as frames:
                yield frames
        except ConversationStreamUnavailableError:
            raise
        except ConnectionError as exc:
            raise ConversationStreamUnavailableError(503) from exc
