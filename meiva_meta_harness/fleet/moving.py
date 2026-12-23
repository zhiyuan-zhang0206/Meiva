"""A move between two Hosts over the network: the command, and what the Hosts ask each other.

The command runs on the Host the Agent is leaving, whichever Host it was given to. That Host asks
the target to check, then to pull the bundle from it, then to take the Agent.
"""

import asyncio
import logging
import queue
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Mapping,
)
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Never
from uuid import UUID

from pydantic import ValidationError

from base.daemon.http_transport import IteratorBody, RouteAnswer, ServedRoute
from meiva_meta_harness.agent_host.invocation.host_runtime.config import StrictJSON
from meiva_meta_harness.agent_host.moving.contracts import (
    MOVE_PATH,
    AbandonReply,
    AbandonRequest,
    ActivateReply,
    ActivateRequest,
    CheckReply,
    CheckRequest,
    MoveLine,
    TransferId,
)
from meiva_meta_harness.agent_host.moving.source import (
    MoveRefusedError,
    MoveUnfinishedError,
    SourceHost,
)
from meiva_meta_harness.agent_host.moving.target import TargetHost
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_owner, stream_owner
from meiva_meta_harness.fleet.listener import StreamPeerRoute

_CHECK = "/host-local/move/check"
_RECEIVE = "/host-local/move/receive"
_FETCH = "/host-local/move/fetch"
_ACTIVATE = "/host-local/move/activate"
_ABANDON = "/host-local/move/abandon"
_LIMIT = 1 << 20
# A reply that takes long says it is alive this often; a wait ends after `_IDLE_S` without a byte.
_HEARTBEAT_S = 5.0
_IDLE_S = 25.0
_NDJSON = "application/x-ndjson"
_log = logging.getLogger(__name__)


class MoveCommand(StrictJSON):
    agent: UUID | int
    to: str | None = None
    message: str | None = None
    cancel: bool = False
    forwarded: bool = False
    """Another Host already looked for the one the Agent is leaving."""


class _Receive(StrictJSON):
    transfer_id: TransferId
    source: str


class _Fetch(StrictJSON):
    transfer_id: TransferId
    target: str


class _Answer(StrictJSON):
    reply: str | None = None
    error: str | None = None


def _refused(status: int) -> RouteAnswer:
    return status, b'{"error":"move request refused"}', "application/json"


async def _nothing() -> None:
    return None


async def _alive[T](job: asyncio.Task[T]) -> AsyncIterator[bytes]:
    """A blank every few seconds until `job` is done."""
    while not job.done():
        _ = await asyncio.wait((job,), timeout=_HEARTBEAT_S)
        if not job.done():
            yield b" "


async def _pulled(
    chunks: AsyncIterator[bytes], abort: asyncio.Event, stop: asyncio.Event
) -> bytes | None:
    """The next piece of the bundle, unless the source gave up or this Host is stopping."""
    piece = asyncio.ensure_future(anext(chunks, None))
    ends = [asyncio.ensure_future(event.wait()) for event in (abort, stop)]
    try:
        _ = await asyncio.wait((piece, *ends), return_when=asyncio.FIRST_COMPLETED)
        if not piece.done():
            raise ConnectionAbortedError("the transfer was given up")
        return piece.result()
    finally:
        for waiter in (*ends, piece):
            _ = waiter.cancel()
        _ = await asyncio.wait((piece, *ends))


def _blocking(
    chunks: AsyncIterator[bytes],
    loop: asyncio.AbstractEventLoop,
    abort: asyncio.Event,
    stop: asyncio.Event,
) -> Iterator[bytes]:
    """The pieces for the thread that unpacks them."""
    while True:
        piece = asyncio.run_coroutine_threadsafe(_pulled(chunks, abort, stop), loop).result()
        if piece is None:
            return
        yield piece


async def _pieces(bundle: Iterator[bytes]) -> AsyncGenerator[bytes]:
    while (piece := await asyncio.to_thread(next, bundle, None)) is not None:
        yield piece


@dataclass(frozen=True, slots=True)
class _PeerTarget:
    """The Host an Agent moves to, over the network."""

    moves: "HostMoves"
    host: str

    async def _ask(self, path: str, request: StrictJSON) -> str | None:
        return await self.moves.ask(self.host, path, request)

    async def check(self, request: CheckRequest) -> CheckReply:
        return CheckReply.model_validate_json(await self._ask(_CHECK, request) or "")

    async def receive(self, transfer_id: str, bundle: Iterator[bytes]) -> None:
        self.moves.outbox[transfer_id] = (self.host, bundle)
        try:
            _ = await self._ask(_RECEIVE, _Receive(transfer_id=transfer_id, source=self.moves.node))
        finally:
            _ = self.moves.outbox.pop(transfer_id, None)

    async def activate(self, request: ActivateRequest) -> ActivateReply:
        return ActivateReply.model_validate_json(await self._ask(_ACTIVATE, request) or "")

    async def abandon(self, request: AbandonRequest) -> AbandonReply:
        return AbandonReply.model_validate_json(await self._ask(_ABANDON, request) or "")


@dataclass(frozen=True, slots=True)
class HostMoves:
    """This Host's side of every move, as the one an Agent leaves and the one it goes to."""

    source: SourceHost
    target: TargetHost
    exchange: AgentMessagePeerExchange | None
    lookup_alias: Callable[[int], Awaitable[UUID | None]]
    # The bundles this Host is sending: each is given once, to the Host it was made for.
    outbox: dict[str, tuple[str, Iterator[bytes]]] = field(
        default_factory=dict[str, tuple[str, Iterator[bytes]]]
    )

    @property
    def node(self) -> str:
        return self.source.workers.writes.node.local_node

    @property
    def _peers(self) -> frozenset[str]:
        return self.source.workers.writes.node.known_hosts - {self.node}

    def local_route(self) -> dict[tuple[str, str], ServedRoute]:
        return {("POST", MOVE_PATH): self.command}

    def peer_routes(self) -> tuple[StreamPeerRoute, ...]:
        routes = {
            MOVE_PATH: self.command,
            _CHECK: self._check,
            _RECEIVE: self._receive,
            _FETCH: self._fetch,
            _ACTIVATE: self._activate,
            _ABANDON: self._abandon,
        }
        return tuple(StreamPeerRoute(path, handler, _LIMIT) for path, handler in routes.items())

    async def ask(self, host: str, path: str, request: StrictJSON) -> str | None:
        if self.exchange is None:
            raise ConnectionError("this Host has no other Host to ask")
        raw = await ask_owner(
            self.exchange,
            host,
            path,
            request.model_dump_json().encode(),
            limit=_LIMIT,
            timeout=_IDLE_S,
            total=False,
        )
        answer = _Answer.model_validate_json(raw)
        if answer.error is not None:
            raise ConnectionError(answer.error)
        return answer.reply

    def _answering(
        self,
        work: Coroutine[object, object, StrictJSON | None],
        abort: asyncio.Event | None = None,
    ) -> RouteAnswer:
        """The result of `work` as a reply that stays open while it runs."""

        async def answer() -> _Answer:
            try:
                reply = await work
            except Exception as error:
                _log.warning("A move request failed: %s", error)
                return _Answer(error=str(error))
            return _Answer(reply=None if reply is None else reply.model_dump_json())

        job = self.source.workers.tasks.create_task(answer())

        async def body() -> AsyncIterator[bytes]:
            async for blank in _alive(job):
                yield blank
            yield job.result().model_dump_json().encode()

        async def close() -> None:
            if abort is not None:
                abort.set()

        return 200, IteratorBody(body(), close), "application/json"

    async def _check(self, raw: bytes) -> RouteAnswer:
        try:
            request = CheckRequest.model_validate_json(raw)
        except ValidationError:
            return _refused(400)
        if request.source not in self._peers:
            return _refused(403)
        return self._answering(self.target.check(request))

    async def _receive(self, raw: bytes) -> RouteAnswer:
        try:
            request = _Receive.model_validate_json(raw)
        except ValidationError:
            return _refused(400)
        if request.source not in self._peers:
            return _refused(403)
        abort = asyncio.Event()
        return self._answering(self._pull(request, abort), abort)

    async def _pull(self, request: _Receive, abort: asyncio.Event) -> None:
        exchange = self.exchange
        if exchange is None:
            raise ConnectionError("this Host has no other Host to ask")
        fetch = _Fetch(transfer_id=request.transfer_id, target=self.node)
        stream = await stream_owner(
            exchange, request.source, _FETCH, fetch.model_dump_json().encode()
        )
        async with stream as response:
            pieces = _blocking(
                response.aiter_bytes(),
                asyncio.get_running_loop(),
                abort,
                self.source.workers.stop,
            )
            await self.target.receive(request.transfer_id, pieces)

    async def _fetch(self, raw: bytes) -> RouteAnswer:
        try:
            request = _Fetch.model_validate_json(raw)
        except ValidationError:
            return _refused(400)
        waiting = self.outbox.get(request.transfer_id)
        if waiting is None or waiting[0] != request.target:
            return _refused(404)
        _, bundle = self.outbox.pop(request.transfer_id)
        return 200, IteratorBody(_pieces(bundle), _nothing), "application/octet-stream"

    async def _activate(self, raw: bytes) -> RouteAnswer:
        try:
            request = ActivateRequest.model_validate_json(raw)
        except ValidationError:
            return _refused(400)
        return self._answering(self.target.activate(request))

    async def _abandon(self, raw: bytes) -> RouteAnswer:
        try:
            request = AbandonRequest.model_validate_json(raw)
        except ValidationError:
            return _refused(400)
        return self._answering(self.target.abandon(request))

    async def command(self, raw: bytes) -> RouteAnswer:
        """Lines of progress, then how it ended. Dropping the request does not stop the move."""
        try:
            request = MoveCommand.model_validate_json(raw)
        except ValidationError:
            return _refused(400)
        lines: queue.SimpleQueue[str] = queue.SimpleQueue()

        async def run() -> MoveLine:
            try:
                await self._command(request, lines.put)
            except Exception as error:
                _log.warning("The move command for %s failed: %s", request.agent, error)
                target = error.target if isinstance(error, MoveUnfinishedError) else None
                return MoveLine(error=str(error), unfinished=target)
            return MoveLine(done=True)

        job = self.source.workers.tasks.create_task(run())
        return 200, IteratorBody(_progress(job, lines), _nothing), _NDJSON

    async def _command(self, request: MoveCommand, report: Callable[[str], None]) -> None:
        agent = request.agent
        if isinstance(agent, int):
            found = await self.lookup_alias(agent)
            if found is None:
                raise MoveRefusedError(f"there is no agent {agent}")
            agent = found
        entry = await asyncio.to_thread(self.source.registry.entry, agent)
        if not request.forwarded:
            leaving = await self._leaving(agent, request, here=entry is not None)
            if leaving is not None:
                await self._forward(leaving, request, agent, report)
                return
        if not request.cancel:
            to, message = request.to, request.message
            # Finishing a committed move takes the message it was committed with.
            if message is None and entry is not None and entry.moving is not None:
                message = entry.moving.message
            if to is None or message is None:
                raise MoveRefusedError("a move needs a target and a message")
            await self.source.move(agent, to, message, _PeerTarget(self, to), report)
            return
        if entry is None or entry.moving is None:
            raise MoveRefusedError("this Agent has no unfinished move")
        target = entry.moving.target
        await self.source.cancel(
            agent,
            _PeerTarget(self, target),
            lambda: self._holders(agent, self._peers - {target}),
            report,
        )

    async def _leaving(self, agent: UUID, request: MoveCommand, *, here: bool) -> str | None:
        """Another Host to run the command on; None when it is this one."""
        if here and request.to != self.node:
            return None
        answered = await self._holders(agent, self._peers)
        having = [host for host, has in answered.items() if has]
        others = [host for host in having if host != request.to]
        if len(others) > 1:
            raise MoveRefusedError(
                f"more than one Host has this Agent ({', '.join(others)}): "
                "run the command on the one it is leaving"
            )
        if others:
            return others[0]
        # With no other, the Agent is here, or already on the target named: `move` says which.
        if not here and (request.to not in having or request.to == self.node):
            _refuse_unfound(agent, answered)
        return None

    async def _holders(self, agent: UUID, hosts: frozenset[str]) -> dict[str, bool | None]:
        """Which of `hosts` has the Agent; None for one that did not answer."""
        ask = CheckRequest(agent=agent, source=self.node)
        ordered = sorted(hosts)
        replies = await asyncio.gather(
            *(_PeerTarget(self, host).check(ask) for host in ordered), return_exceptions=True
        )
        return {
            host: reply.present if isinstance(reply, CheckReply) else None
            for host, reply in zip(ordered, replies, strict=True)
        }

    async def _forward(
        self, host: str, request: MoveCommand, agent: UUID, report: Callable[[str], None]
    ) -> None:
        if self.exchange is None:
            raise ConnectionError("this Host has no other Host to ask")
        onward = request.model_copy(update={"agent": agent, "forwarded": True})
        stream = await stream_owner(
            self.exchange, host, MOVE_PATH, onward.model_dump_json().encode()
        )
        async with stream as response:
            async for text in response.aiter_lines():
                if not text:
                    continue
                said = MoveLine.model_validate_json(text)
                if said.error is not None:
                    if said.unfinished is not None:
                        raise MoveUnfinishedError(said.error, said.unfinished)
                    raise MoveRefusedError(said.error)
                if said.done:
                    return
                report(said.line or "")
        raise ConnectionError(f"the reply of {host} ended early")


def _refuse_unfound(agent: UUID, answered: Mapping[str, bool | None]) -> Never:
    silent = [host for host, has in answered.items() if has is None]
    unanswered = f"; not answering: {', '.join(silent)}" if silent else ""
    raise MoveRefusedError(f"no Host that answered has agent {agent}{unanswered}")


def _line(said: MoveLine) -> bytes:
    return said.model_dump_json(exclude_defaults=True).encode() + b"\n"


async def _progress(
    job: asyncio.Task[MoveLine], lines: "queue.SimpleQueue[str]"
) -> AsyncIterator[bytes]:
    quiet = 0.0
    done = False
    while not done:
        done = job.done()
        with suppress(queue.Empty):
            while True:
                yield _line(MoveLine(line=lines.get_nowait()))
                quiet = 0.0
        if done:
            break
        _ = await asyncio.wait((job,), timeout=1.0)
        quiet += 1.0
        if quiet >= _HEARTBEAT_S:
            yield b"\n"
            quiet = 0.0
    yield _line(job.result())
