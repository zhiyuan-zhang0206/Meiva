# meiva:link meiva_meta_harness/fleet/README.md
"""The Agent list as a held stream: each Host says its own part, the page's Host merges them.

One set of peer streams per Host, whatever the number of pages, and only while a page reads.
What a peer said lives as long as its stream: a Host that stops answering leaves the list."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, TypeAdapter, ValidationError

from base.daemon.http_transport import IteratorBody, RouteAnswer
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    LocalRosterSnapshot,
    roster_focus,
    roster_rows,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus
from meiva_meta_harness.domain.peer_contract.trust import canonical_json
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import PULL_TIMEOUT_S, stream_owner
from meiva_meta_harness.fleet.listener import StreamPeerRoute
from meiva_meta_harness.fleet.user.roster_feed import (
    RosterFeed,
    RosterPart,
)
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import MAX_USER_REQUEST

_log = logging.getLogger(__name__)

ROSTER_STREAM_PEER_PATH = "/host-local/user-peer-roster-stream"
_CONTENT = "text/event-stream"
# Without it a reader cannot tell a quiet Host from a dead connection.
HEARTBEAT_S = 10.0
# A page that reloads finds the peer streams still open.
_LINGER_S = 3.0
_RECONNECT_MAX_S = 30.0
# A peer that sleeps or drops off the network closes nothing: its silence is the only sign.
PEER_SILENCE_S = 25.0
# A birth edge no Host could give is asked for again at the next change after this long.
_BIRTHS_RETRY_S = 5.0


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PeerRosterRequest(_Wire):
    ingress: str
    focuses: tuple[RosterFocus, ...]
    ancestors: tuple[UUID7, ...] = ()


def _required_hidden_ancestors(
    snapshots: tuple[LocalRosterSnapshot, ...],
    births: Mapping[UUID, UUID | None],
) -> frozenset[UUID]:
    """Hidden ancestors connecting active cross-host workers up to their nearest listed row."""
    listed = {row.agent for snap in snapshots for row in snap.agents}
    parents: dict[UUID, UUID] = {child: parent for child, parent in births.items() if parent}
    for snap in snapshots:
        parents.update(snap.parents)
        parents.update(snap.nested)
    required: set[UUID] = set()
    for snap in snapshots:
        for item in snap.workers:
            if not item.worker.active:
                continue
            current: UUID | None = item.parent
            seen: set[UUID] = set()
            while current is not None and current not in seen and current not in listed:
                seen.add(current)
                required.add(current)
                current = parents.get(current)
    return frozenset(required)


class PeerRosterFrame(_Wire):
    """A Host's part: all of it first, then what differs from what this stream already sent."""

    seq: int
    release: str | None
    notifications: str
    schedules: str
    balances: str
    reset: bool
    agents: tuple[dict[str, object], ...]
    removed: tuple[str, ...]
    rest: dict[str, object] | None
    """The snapshot's `parents`, `nested`, `parentless` and `workers`; None while unchanged."""


def _event(value: dict[str, object]) -> bytes:
    return b"data: " + canonical_json(value) + b"\n\n"


_ROWS: TypeAdapter[list[dict[str, object]]] = TypeAdapter(list[dict[str, object]])


@dataclass(slots=True)
class _Sent:
    """What one stream already carried."""

    agents: dict[str, object]
    rest: object = None
    started: bool = False
    snapshot: LocalRosterSnapshot | None = None


def _diff(sent: _Sent, rows: dict[str, object]) -> tuple[list[object], list[str]]:
    changed = [row for agent, row in rows.items() if sent.agents.get(agent) != row]
    removed = [agent for agent in sent.agents if agent not in rows]
    sent.agents = rows
    return changed, removed


def _peer_frame(sent: _Sent, part: RosterPart) -> bytes:
    agents: list[object] = []
    removed: list[str] = []
    rest: object = None
    if part.snapshot is not sent.snapshot:
        sent.snapshot = part.snapshot
        value: dict[str, object] = part.snapshot.model_dump(mode="json")
        rows: dict[str, object] = {
            str(row["agent"]): row for row in _ROWS.validate_python(value.pop("agents"))
        }
        _ = value.pop("node")
        agents, removed = _diff(sent, rows)
        rest, sent.rest = (None if value == sent.rest else value), value
    reset, sent.started = not sent.started, True
    return _event(
        {
            "seq": part.seq,
            "release": part.release,
            "notifications": part.notifications,
            "schedules": part.schedules,
            "balances": part.balances,
            "reset": reset,
            "agents": agents,
            "removed": removed,
            "rest": rest,
        }
    )


@dataclass(slots=True)
class _Held:
    """What one peer said on its open stream."""

    agents: dict[str, object]
    rest: dict[str, object]
    part: RosterPart | None = None

    def apply(self, node: str, frame: PeerRosterFrame) -> None:
        unchanged = not (frame.reset or frame.agents or frame.removed or frame.rest is not None)
        if unchanged and self.part is not None:
            self.part = RosterPart(
                frame.seq,
                frame.release,
                self.part.snapshot,
                frame.notifications,
                frame.schedules,
                frame.balances,
            )
            return
        if frame.reset:
            self.agents, self.rest = {}, {}
        for agent in frame.removed:
            _ = self.agents.pop(agent, None)
        self.agents |= {str(row["agent"]): row for row in frame.agents}
        if frame.rest is not None:
            self.rest = frame.rest
        snapshot = LocalRosterSnapshot.model_validate_json(
            canonical_json({"node": node, "agents": list(self.agents.values()), **self.rest})
        )
        self.part = RosterPart(
            frame.seq,
            frame.release,
            snapshot,
            frame.notifications,
            frame.schedules,
            frame.balances,
        )


@dataclass(slots=True)
class _Merged:
    """The rows last merged for one page, and what they were merged from."""

    snapshots: tuple[LocalRosterSnapshot, ...] = ()
    silent: frozenset[str] = frozenset()
    rows: dict[str, object] = field(default_factory=dict[str, object])
    complete: bool = False
    at: float = 0.0

    def holds(
        self, snapshots: tuple[LocalRosterSnapshot, ...], silent: frozenset[str], now: float
    ) -> bool:
        return (
            len(snapshots) == len(self.snapshots)
            and all(new is old for new, old in zip(snapshots, self.snapshots, strict=True))
            and silent == self.silent
            and (self.complete or now - self.at < _BIRTHS_RETRY_S)
        )


@dataclass(slots=True)
class _PageSent:
    """What one page's stream already carried."""

    rows: _Sent = field(default_factory=lambda: _Sent({}))
    unavailable: list[str] = field(default_factory=list[str])
    pending: list[str] = field(default_factory=list[str])
    hosts: dict[str, object] = field(default_factory=dict[str, object])
    notifications: dict[str, str] | None = None
    schedules: dict[str, str] | None = None
    balances: dict[str, str] | None = None

    def frames(
        self,
        rows: dict[str, object],
        parts: dict[str, RosterPart],
        unavailable: list[str],
        pending: list[str],
    ) -> Iterator[bytes]:
        """The frames that bring the page up to `parts`. A `pending` Host has not answered yet:
        it is neither shown as unavailable nor taken to have no rows."""
        agents, removed = _diff(self.rows, rows)
        hosts: dict[str, object] = {
            node: {"seq": part.seq, "release": part.release} for node, part in parts.items()
        }
        reset, self.rows.started = not self.rows.started, True
        said = (unavailable, pending, hosts)
        if reset or agents or removed or said != (self.unavailable, self.pending, self.hosts):
            self.unavailable, self.pending, self.hosts = said
            yield _event(
                {
                    "type": "roster",
                    "reset": reset,
                    "agents": agents,
                    "removed": removed,
                    "unavailable_hosts": unavailable,
                    "pending_hosts": pending,
                    "hosts": hosts,
                }
            )
        notified = {node: part.notifications for node, part in parts.items()}
        if notified != self.notifications:
            self.notifications = notified
            yield _event({"type": "changed", "kind": "notifications"})
        scheduled = {node: part.schedules for node, part in parts.items()}
        if scheduled != self.schedules:
            self.schedules = scheduled
            yield _event({"type": "changed", "kind": "schedules"})
        stored = {node: part.balances for node, part in parts.items()}
        if stored != self.balances:
            self.balances = stored
            yield _event({"type": "changed", "kind": "balances"})


class RosterStreams:
    """One per Host, on its event loop. `relay` is None on a Host without peers."""

    def __init__(
        self,
        feed: RosterFeed,
        relay: UserRelay | None,
        on_peer_connected: Callable[[], None],
        *,
        heartbeat_s: float = HEARTBEAT_S,
        linger_s: float = _LINGER_S,
        silence_s: float = PEER_SILENCE_S,
    ) -> None:
        self.feed, self.relay = feed, relay
        self._on_peer_connected = on_peer_connected
        self._heartbeat_s, self._linger_s = heartbeat_s, linger_s
        self._silence_s = silence_s
        self.peers: dict[str, _Held] = {}
        self.silent: set[str] = set()
        self._pages: set[asyncio.Event] = set()
        self._focuses: Counter[RosterFocus] = Counter()
        self._ancestors: frozenset[UUID] = frozenset()
        self._dialled: frozenset[RosterFocus] = frozenset()
        self._dialled_ancestors: frozenset[UUID] = frozenset()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closing: asyncio.TimerHandle | None = None

    def _wake_pages(self) -> None:
        for page in self._pages:
            page.set()

    def _dial(self) -> None:
        """A task per peer, asking for the focuses and cross-host hidden ancestors the pages need.
        A restart keeps what the peer said until its new first frame replaces it."""
        wanted = frozenset(self._focuses)
        wanted_ancestors = self._ancestors
        restart = wanted != self._dialled or wanted_ancestors != self._dialled_ancestors
        self._dialled = wanted
        self._dialled_ancestors = wanted_ancestors
        relay = self.relay
        if relay is None or (exchange := relay.exchange) is None:
            return
        for node in relay.peer_nodes - {self.feed.api.node}:
            if (task := self._tasks.get(node)) is not None:
                if not restart:
                    continue
                _ = task.cancel()
            self._tasks[node] = asyncio.get_running_loop().create_task(self._follow(node, exchange))

    def close(self) -> None:
        """End every peer stream and drop what the peers said."""
        if self._closing is not None:
            self._closing.cancel()
        self._closing = None
        for task in self._tasks.values():
            _ = task.cancel()
        self._tasks.clear()
        self.peers.clear()
        self.silent.clear()

    async def _follow(self, node: str, exchange: AgentMessagePeerExchange) -> None:
        delay = 1.0
        while True:
            try:
                await self._read(node, exchange)
            except (ConnectionError, OSError, ValueError) as error:
                _log.debug("Agent list stream of %s ended: %s", node, type(error).__name__)
            except Exception:
                # A fault here must not leave the Host's last rows on the page for good.
                _log.exception("Agent list stream of %s failed", node)
            if node not in self.silent:
                # A stream that answered starts its retries over.
                delay = 1.0 if node in self.peers else delay
                _ = self.peers.pop(node, None)
                self.silent.add(node)
                self._wake_pages()
            await asyncio.sleep(delay)
            delay = min(2 * delay, _RECONNECT_MAX_S)

    async def _read(self, node: str, exchange: AgentMessagePeerExchange) -> None:
        request = PeerRosterRequest(
            ingress=self.feed.api.node,
            focuses=tuple(self._dialled),
            ancestors=tuple(sorted(self._dialled_ancestors)),
        )
        # Each Host owns its own part, so this is a held read from its owner.
        async with await stream_owner(
            exchange, node, ROSTER_STREAM_PEER_PATH, request.model_dump_json().encode()
        ) as response:
            held = _Held({}, {})
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(self._silence_s) as silence:
                async for line in response.aiter_lines():
                    silence.reschedule(loop.time() + self._silence_s)
                    if not line.startswith("data: ") or line == 'data: {"type":"ping"}':
                        continue
                    frame = PeerRosterFrame.model_validate_json(line.removeprefix("data: "))
                    first = held.part is None
                    held.apply(node, frame)
                    self.peers[node] = held
                    self.silent.discard(node)
                    if first:
                        self._on_peer_connected()
                    self._wake_pages()

    @asynccontextmanager
    async def open(self, address: str | None) -> AsyncGenerator[AsyncIterator[bytes]]:
        """One page's stream. `address` names a hidden Agent the page has open; `ValueError` for
        one that is no UUID or alias."""
        focus = None if address is None else roster_focus(canonical_json({"focus": address}))
        changed = asyncio.Event()
        focuses = () if focus is None else (focus,)
        self._pages.add(changed)
        self._focuses.update(focuses)
        if self._closing is not None:
            self._closing.cancel()
            self._closing = None
        self._dial()
        stop = self.feed.watch(focuses, changed)
        frames = self._frames(focus, changed)
        try:
            yield frames
        finally:
            await frames.aclose()
            stop()
            self._pages.discard(changed)
            self._focuses.subtract(focuses)
            self._focuses = +self._focuses
            if not self._pages:
                self._closing = asyncio.get_running_loop().call_later(self._linger_s, self.close)

    async def _frames(
        self, focus: RosterFocus | None, changed: asyncio.Event
    ) -> AsyncGenerator[bytes]:
        page, merged = _PageSent(), _Merged()
        while True:
            try:
                async with asyncio.timeout(self._heartbeat_s):
                    _ = await changed.wait()
            except TimeoutError:
                yield _event({"type": "ping"})
                continue
            changed.clear()
            local = self.feed.part
            if local is None:
                continue
            parts = {self.feed.api.node: local} | {
                node: held.part for node, held in self.peers.items() if held.part is not None
            }
            await self._merge(focus, parts, merged)
            for frame in page.frames(merged.rows, parts, sorted(self.silent), self._pending(parts)):
                yield frame

    def _pending(self, parts: dict[str, RosterPart]) -> list[str]:
        """The peers a stream is open to that have said nothing yet."""
        return sorted(self._tasks.keys() - parts.keys() - self.silent)

    async def _merge(
        self, focus: RosterFocus | None, parts: dict[str, RosterPart], merged: _Merged
    ) -> None:
        """Bring `merged` up to `parts`; nothing to do when no Host's rows are new."""
        snapshots = tuple(part.snapshot for part in parts.values())
        silent = frozenset(self.silent)
        loop = asyncio.get_running_loop()
        if merged.holds(snapshots, silent, loop.time()):
            return
        births: dict[UUID, UUID | None] = {}
        merged.complete = True
        if self.relay is not None:
            deadline = loop.time() + PULL_TIMEOUT_S
            merged.complete = await self.relay.complete_births(
                snapshots, tuple(sorted(silent)), deadline
            )
            births = self.relay.births
        merged.snapshots, merged.silent, merged.at = snapshots, silent, loop.time()
        required = _required_hidden_ancestors(snapshots, births)
        if required != self._ancestors:
            self._ancestors = required
            self._dial()
        merged.rows = {str(row["agent"]): row for row in roster_rows(focus, snapshots, births)}

    async def receive(self, body: bytes) -> RouteAnswer:
        try:
            request = PeerRosterRequest.model_validate_json(body)
        except ValidationError:
            return 400, b'{"error":"invalid stream request"}', "application/json"
        if request.ingress == self.feed.api.node or not self.feed.api.writes.is_known_host(
            request.ingress
        ):
            return 403, b'{"error":"unknown stream ingress"}', "application/json"
        # A Host that woke up asks nobody by itself until something on it needs to. Its asking
        # here is how this one learns it is back.
        self._on_peer_connected()
        frames = self._own_frames(request.focuses, frozenset(request.ancestors))

        async def close() -> None:
            with suppress(RuntimeError):
                await frames.aclose()

        return 200, IteratorBody(frames, close), _CONTENT

    async def _own_frames(
        self, focuses: tuple[RosterFocus, ...], ancestors: frozenset[UUID] = frozenset()
    ) -> AsyncGenerator[bytes]:
        """This Host's part for a peer. It passes on nobody else's."""
        changed = asyncio.Event()
        stop = self.feed.watch(focuses, changed, keep_hidden=ancestors)
        sent = _Sent({})
        try:
            while True:
                try:
                    async with asyncio.timeout(self._heartbeat_s):
                        _ = await changed.wait()
                except TimeoutError:
                    yield _event({"type": "ping"})
                    continue
                changed.clear()
                if (part := self.feed.part) is not None:
                    yield _peer_frame(sent, part)
        finally:
            stop()

    def route(self) -> StreamPeerRoute:
        return StreamPeerRoute(ROSTER_STREAM_PEER_PATH, self.receive, MAX_USER_REQUEST)
