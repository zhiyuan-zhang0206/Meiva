"""The host's derived notification snapshot: open questions and unread output."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from threading import Lock
from uuid import UUID

from base.agents.messages.reply_intent import normalize_last_message_text
from base.api_contracts.conversation.open_question import PendingQuestion
from base.api_contracts.runtime_event import AgentAlias
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
    RosterCache,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    read_open_questions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    display_name,
    effective_label,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    read_chat_view,
    read_user_choice,
)
from meiva_meta_harness.browser_http.notification_wire import (
    Notification,
    NotificationSnapshot,
    question_tag,
    unread_tag,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.peer_contract.authority import AuthorityState
from meiva_meta_harness.domain.to_user.delivery.preview import unread_preview
from meiva_meta_harness.domain.to_user.delivery.read_state import read_state
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import latest_publication_seq

_log = logging.getLogger(__name__)

type RemoteSnapshotReader = Callable[
    [], Awaitable[tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]]
]


@dataclass(slots=True)
class _SnapshotCache:
    monotonic: Callable[[], float]
    ttl_s: float
    lock: Lock = field(default_factory=Lock)
    waiter: asyncio.Future[NotificationSnapshot] | None = None
    value: NotificationSnapshot | None = None
    valid_until: float = 0.0

    async def read(
        self, compute: Callable[[], Awaitable[NotificationSnapshot]]
    ) -> NotificationSnapshot:
        loop = asyncio.get_running_loop()
        leader = False
        with self.lock:
            if self.value is not None and self.monotonic() < self.valid_until:
                return self.value
            waiter = self.waiter
            if waiter is None or waiter.done() or waiter.get_loop() is not loop:
                waiter = loop.create_future()
                self.waiter = waiter
                leader = True
        if not leader:
            return await asyncio.shield(waiter)
        try:
            result = await compute()
        except BaseException as error:
            with self.lock:
                if self.waiter is waiter:
                    self.waiter = None
                if not waiter.done():
                    waiter.set_exception(error)
                    _ = waiter.exception()
            raise
        with self.lock:
            if self.waiter is waiter:
                self.waiter = None
            if self.ttl_s > 0:
                self.value = result
                self.valid_until = self.monotonic() + self.ttl_s
            else:
                self.value = None
                self.valid_until = 0.0
            if not waiter.done():
                waiter.set_result(result)
        return result


def _local_scope(state: AuthorityState) -> None:
    if not state.writable:
        raise NotCurrentHostError("Notifications require the Agent's writable local host")


_LOCAL_SCOPE: HostScopeCheck = _local_scope


@dataclass(frozen=True, slots=True)
class _VisibleAgent:
    agent: UUID
    alias: AgentAlias | None
    display: str
    unread_seq: int | None
    questions: tuple[PendingQuestion, ...]


@dataclass(frozen=True, slots=True)
class HostNotifications:
    """One host's notification snapshot, derived from each visible local Agent's state.

    `local_agents`, `birth_displays`, `birth_labels` and `alias_for` read the host's live
    sets, so a newly born, archived, hidden or relabelled Agent changes the next snapshot.
    """

    writes: HostLocalWrites
    local_agents: Callable[[], Iterable[UUID]]
    birth_displays: Callable[[UUID], bool]
    birth_labels: Callable[[UUID], str | None]
    alias_for: Callable[[UUID], AgentAlias | None]
    projection: ProjectionReader
    remote_snapshots: RemoteSnapshotReader | None = None
    monotonic: Callable[[], float] = time.monotonic
    snapshot_ttl_s: float = 0.75
    _previews: dict[UUID, tuple[int, str]] = field(
        default_factory=dict[UUID, tuple[int, str]], init=False
    )
    _cache_lock: Lock = field(default_factory=Lock, init=False)
    _shown_by_user: RosterCache[UUID] = field(default_factory=RosterCache[UUID], init=False)
    _local_cache: _SnapshotCache = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.snapshot_ttl_s < 0:
            raise ValueError("Notification snapshot cache TTL must not be negative")
        object.__setattr__(
            self, "_local_cache", _SnapshotCache(self.monotonic, self.snapshot_ttl_s)
        )

    async def snapshot(self) -> NotificationSnapshot:
        remote = self.remote_snapshots
        if remote is None:
            return await self.local_snapshot()
        local, (snapshots, unavailable) = await asyncio.gather(self.local_snapshot(), remote())
        return merge_snapshots(local, snapshots, unavailable_hosts=unavailable)

    async def local_snapshot(self) -> NotificationSnapshot:
        """This host's local snapshot, shared by local routes and the peer route."""
        return await self._local_cache.read(self._compute_local_snapshot)

    async def _compute_local_snapshot(self) -> NotificationSnapshot:
        visible = await asyncio.to_thread(self._read_visible_agents)
        self._retain_previews({item.agent for item in visible})
        rows: list[Notification] = []
        for item in visible:
            if item.unread_seq is not None:
                body = await self._preview(item.agent, item.unread_seq)
                rows.append(
                    Notification(
                        tag=unread_tag(item.agent),
                        kind="unread",
                        agent=item.agent,
                        alias=item.alias,
                        subject=item.display,
                        body=body,
                    )
                )
            for question in item.questions:
                rows.append(
                    Notification(
                        tag=question_tag(item.agent, question.id),
                        kind="question",
                        agent=item.agent,
                        alias=item.alias,
                        subject=question.title,
                        body=item.display,
                    )
                )
        rows.sort(key=lambda row: row.tag)
        return NotificationSnapshot(notifications=tuple(rows), unavailable_hosts=())

    def _read_visible_agents(self) -> list[_VisibleAgent]:
        visible: list[_VisibleAgent] = []
        agents = sorted(set(self.local_agents()))
        born_displayed = {agent: self.birth_displays(agent) for agent in agents}
        shown_since = self._shown_by_the_user([a for a in agents if not born_displayed[a]])
        for agent in agents:
            born = born_displayed[agent]
            if not born and agent not in shown_since:
                continue
            try:
                with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
                    view = read_chat_view(conn, born_displayed=born)
                    if view.hidden:
                        continue
                    state = read_state(conn)
                    latest = latest_publication_seq(conn)
                    questions = tuple(read_open_questions(conn))
                    label = effective_label(conn, self.birth_labels(agent))
                alias = self.alias_for(agent)
            except (NotCurrentHostError, OSError, SQLiteError, TypeError, ValueError) as error:
                _log.warning(
                    "Notification snapshot skipped agent %s: %s", agent, type(error).__name__
                )
                continue
            visible.append(
                _VisibleAgent(
                    agent,
                    alias,
                    display_name(agent, alias, label),
                    latest if latest > state.seen_seq else None,
                    questions,
                )
            )
        return visible

    def _shown_by_the_user(self, born_hidden: list[UUID]) -> set[UUID]:
        """Those of `born_hidden` the user has since shown. A host carries thousands of hidden
        workers, so an unchanged agent.db is not reopened."""

        def project(agent: UUID, conn: Connection, _state: object) -> UUID | None:
            return agent if read_user_choice(conn) else None

        return set(
            self.writes.read_roster_snapshots(born_hidden, project, cache=self._shown_by_user)
        )

    async def _preview(self, agent: UUID, latest_seq: int) -> str | None:
        cached = self._cached_preview(agent, latest_seq)
        if cached is not None:
            return cached or None
        try:
            reply = await self.projection.read_latest_reply(agent, authorize=_LOCAL_SCOPE)
        except (NotCurrentHostError, OSError, SQLiteError, TypeError, ValueError) as error:
            _log.warning(
                "Notification preview unavailable for agent %s: %s", agent, type(error).__name__
            )
            return None
        if reply is None:
            return None
        preview = unread_preview(normalize_last_message_text(reply))
        with self._cache_lock:
            self._previews[agent] = (latest_seq, preview)
        return preview or None

    def _cached_preview(self, agent: UUID, latest_seq: int) -> str | None:
        with self._cache_lock:
            hit = self._previews.get(agent)
        return None if hit is None or hit[0] != latest_seq else hit[1]

    def _retain_previews(self, active: set[UUID]) -> None:
        with self._cache_lock:
            for agent in tuple(self._previews):
                if agent not in active:
                    del self._previews[agent]


def merge_snapshots(
    local: NotificationSnapshot,
    peers: Sequence[NotificationSnapshot],
    *,
    unavailable_hosts: tuple[str, ...] = (),
) -> NotificationSnapshot:
    """Merge peer snapshots after the local one; the first snapshot owning a tag wins.

    Peers reach this function in stable node order, so a tag conflict resolves to the local
    host first and then the first node in sorted node order; the conflict is logged.
    """
    merged: dict[str, Notification] = {}
    for snapshot in (local, *peers):
        for item in snapshot.notifications:
            previous = merged.get(item.tag)
            if previous is None:
                merged[item.tag] = item
            elif previous != item:
                _log.warning(
                    "Notification tag %s conflicts across snapshots; keeping the earlier one",
                    item.tag,
                )
    return NotificationSnapshot(
        notifications=tuple(merged[tag] for tag in sorted(merged)),
        unavailable_hosts=unavailable_hosts,
    )
