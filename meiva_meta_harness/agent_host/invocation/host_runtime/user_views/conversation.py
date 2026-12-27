from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.live_chat import ConversationStreamUnavailableError
from base.api_contracts.conversation.timeline_v4 import QuestionsStepsFrame, RunStateFrame
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.domain.inbox.host_write import (
    NotCurrentHostError,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.to_user.file_watch import WatchTarget
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy
from meiva_meta_harness.domain.to_user.markdown_images import (
    MarkdownImageCache,
    enrich_item_markdown_images,
)
from meiva_meta_harness.domain.to_user.questions import open_question_ids
from meiva_meta_harness.domain.to_user.steps.host_store import read_agent_steps

from .agent_directory import DirectoryUnavailableError
from .live_chat import ConversationReplay, ConversationStreams

_STORE = TimelineStoreV4()

type FollowFiles = Callable[
    [UUID, Sequence[WatchTarget], Callable[[int], None], asyncio.Event], Awaitable[None]
]


class LocalConversation:
    def __init__(
        self,
        writes: HostLocalWrites,
        streams: ConversationStreams,
        resolve_alias: Callable[[int], Awaitable[UUID | None]],
        read_run: Callable[[UUID, Connection, Runner], RunStateFrame],
        follow_files: FollowFiles,
        *,
        workspaces: Mapping[UUID, Path] | None = None,
        linked_files: LinkedFilePolicy | None = None,
        image_cache: MarkdownImageCache | None = None,
    ) -> None:
        self.writes = writes
        self.streams = streams
        self.resolve_alias = resolve_alias
        self.read_run = read_run
        self.follow_files = follow_files
        self.workspaces = workspaces
        self.linked_files = linked_files
        self.image_cache = image_cache
        self.host = writes.node.local_node

    async def agent(self, address: UUID | int) -> UUID:
        try:
            agent = await self.resolve_alias(address) if isinstance(address, int) else address
        except DirectoryUnavailableError as exc:
            raise ConversationStreamUnavailableError(503) from exc
        if agent is None:
            raise ConversationStreamUnavailableError(404)
        return agent

    @asynccontextmanager
    async def open(
        self,
        address: UUID | int,
        after_rev: int | None = None,
        _hint: str | None = None,
        watch: tuple[WatchTarget, ...] = (),
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        """A Host without peers has nowhere else to look, so it ignores the hinted Host."""
        agent = await self.agent(address)
        async with self.open_local(agent, after_rev=after_rev, watch=watch) as frames:
            yield frames

    @asynccontextmanager
    async def open_local(
        self, agent: UUID, after_rev: int | None = None, watch: tuple[WatchTarget, ...] = ()
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        def authorize() -> None:
            try:
                _ = self.writes.require_active(agent)
            except NotCurrentHostError as exc:
                raise ConversationStreamUnavailableError(409) from exc
            except (PrincipalNotAuthorizedError, KeyError) as exc:
                raise ConversationStreamUnavailableError(404) from exc

        def read_replay(cursor: int) -> ConversationReplay:
            with self.writes.local_turn_transaction(agent, write=False) as (conn, hosted):
                changes = _STORE.read_changes_since(conn, cursor)
                state = (
                    self.read_run(agent, conn, hosted.runner),
                    QuestionsStepsFrame(
                        open_question_ids=open_question_ids(conn),
                        steps_updated_at=read_agent_steps(conn).updated_at,
                    ),
                )
            workspace = None if self.workspaces is None else self.workspaces.get(agent)
            if workspace is not None and changes.items:
                enriched = tuple(
                    enrich_item_markdown_images(
                        item,
                        workspace=workspace,
                        policy=self.linked_files,
                        cache=self.image_cache,
                    )
                    for item in changes.items
                )
                changes = replace(changes, items=enriched)
            return ConversationReplay(changes, state)

        try:
            async with self.streams.subscribe(
                agent,
                partial(asyncio.to_thread, authorize),
                after_rev=after_rev,
                read_replay=lambda cursor: asyncio.to_thread(read_replay, cursor),
                follow_files=partial(self.follow_files, agent, watch) if watch else None,
            ) as frames:
                yield frames
        except ConversationStreamUnavailableError:
            raise
        except ConnectionError as exc:
            raise ConversationStreamUnavailableError(503) from exc
