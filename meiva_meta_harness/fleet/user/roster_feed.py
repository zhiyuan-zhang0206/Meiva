# meiva:link meiva_meta_harness/fleet/README.md
"""This Host's own part of the Agent list, recomputed when something it is built from changes.

It exists only while somebody reads it. A change on disk or in memory marks `Changes`; what
expires with time gets one timer. Nothing is read on a schedule."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from base.api_contracts.conversation.live_chat import LiveDescendant, LiveUserAgent
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    HostLocalAPI,
    LocalRosterSnapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    AgentRecord,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus
from meiva_meta_harness.agent_host.invocation.roster_changes import Changes

_log = logging.getLogger(__name__)

# Changes this close together are one recomputation, so at most five a second.
COALESCE_S = 0.2
# A read that failed is tried again, also when nothing else changes.
_RETRY_S = 1.0


@dataclass(frozen=True, slots=True)
class RosterPart:
    """What one Host says of itself at one moment."""

    seq: int
    """Every change counted up to here is in it."""
    release: str | None
    snapshot: LocalRosterSnapshot
    notifications: str
    """A digest: it differs when the Host's notification snapshot may."""
    schedules: str
    balances: str
    """A digest of the subscription readings the Host has stored."""


def _digest(values: Iterable[object]) -> str:
    return sha256(repr(sorted(repr(value) for value in values)).encode()).hexdigest()


def _notification_digest(snapshot: LocalRosterSnapshot, records: Mapping[UUID, AgentRecord]) -> str:
    return _digest(
        (row.agent, row.alias, row.label, record.latest_seq if unread else None, record.questions)
        for row in snapshot.agents
        if (view := row.chat_view) is not None
        and not view.hidden
        and (record := records.get(row.agent)) is not None
        and ((unread := view.unread) or record.questions)
    )


def _activity_nodes(snapshot: LocalRosterSnapshot) -> Iterable[LiveUserAgent | LiveDescendant]:
    for row in snapshot.agents:
        yield row
        yield from row.descendants or ()
        yield from (item.worker for item in row.worker_observations or ())
    yield from (item.worker for item in snapshot.workers)


def _next_expiry(snapshot: LocalRosterSnapshot, now: datetime) -> datetime | None:
    """The first moment after `now` at which time alone changes what the rows say."""
    moments: list[datetime | None] = []
    for node in _activity_nodes(snapshot):
        moments.extend(shell.expires_at for shell in node.shells or ())
        for schedule in node.active_schedules or ():
            moments.extend((schedule.next_launch_at, schedule.expires_at))
    return min((at for at in moments if at is not None and at > now), default=None)


class RosterFeed:
    """One per Host, on its event loop."""

    def __init__(
        self,
        api: HostLocalAPI,
        changes: Changes,
        now: Callable[[], datetime],
        release: str | None,
        *,
        balances: Callable[[], Iterable[object]] = tuple,
        coalesce_s: float = COALESCE_S,
    ) -> None:
        self.api, self.changes, self.release = api, changes, release
        self._now = now
        self._balances = balances
        self._coalesce_s = coalesce_s
        self.part: RosterPart | None = None
        self._focuses: Counter[RosterFocus] = Counter()
        self._keep_hidden: Counter[UUID] = Counter()
        self._readers: set[asyncio.Event] = set()
        self._dirty = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def compute(
        self,
        focuses: tuple[RosterFocus, ...] = (),
        keep_hidden: frozenset[UUID] = frozenset(),
    ) -> RosterPart:
        seq = self.changes.seq
        snapshot, records = await self.api.read_roster(*focuses, keep_hidden=keep_hidden)
        node_schedules = await asyncio.to_thread(self.api.read_node_schedules)
        balances = await asyncio.to_thread(self._balances)
        return RosterPart(
            seq,
            self.release,
            snapshot,
            _notification_digest(snapshot, records),
            _digest(
                (
                    node_schedules,
                    self.changes.schedule_runtime_seq,
                    *(
                        (agent, record.schedules_digest)
                        for agent, record in records.items()
                        if record.schedules_digest
                    ),
                )
            ),
            _digest(balances),
        )

    def watch(
        self,
        focuses: Iterable[RosterFocus],
        changed: asyncio.Event,
        *,
        keep_hidden: Iterable[UUID] = (),
    ) -> Callable[[], None]:
        """Set `changed` whenever `part` is new, until the returned function is called."""
        mine = tuple(focuses)
        ancestors = tuple(keep_hidden)
        self._focuses.update(mine)
        self._keep_hidden.update(ancestors)
        self._readers.add(changed)
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())
        elif mine or ancestors:
            self._dirty.set()
        if self.part is not None:
            changed.set()

        def stop() -> None:
            self._focuses.subtract(mine)
            self._focuses = +self._focuses
            self._keep_hidden.subtract(ancestors)
            self._keep_hidden = +self._keep_hidden
            self._readers.discard(changed)
            if not self._readers and self._task is not None:
                _ = self._task.cancel()
                self._task = None
                self.part = None

        return stop

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()

        def changed() -> None:
            _ = loop.call_soon_threadsafe(self._dirty.set)

        with self.changes.listen(changed):
            while True:
                self._dirty.clear()
                wait: float | None = None
                try:
                    part = await self.compute(tuple(self._focuses), frozenset(self._keep_hidden))
                except Exception:
                    # The task has no other caller to raise to; ending it would freeze the list.
                    _log.exception("Cannot read this Host's Agent list")
                    wait = _RETRY_S
                else:
                    self._publish(part)
                    now = self._now()
                    if (expiry := _next_expiry(part.snapshot, now)) is not None:
                        wait = (expiry - now).total_seconds()
                with suppress(TimeoutError):
                    async with asyncio.timeout(wait):
                        _ = await self._dirty.wait()
                await asyncio.sleep(self._coalesce_s)

    def _publish(self, part: RosterPart) -> None:
        if part == self.part:
            return
        # Readers skip their work for a snapshot they already have, told by identity.
        if self.part is not None and part.snapshot == self.part.snapshot:
            part = replace(part, snapshot=self.part.snapshot)
        self.part = part
        for reader in self._readers:
            reader.set()
