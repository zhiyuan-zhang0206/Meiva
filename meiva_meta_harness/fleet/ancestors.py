# meiva:note
# The read of the inherited memory above an Agent across the Hosts that hold its ancestors. A Host
# answers for the consecutive layers it holds, from the asked Agent up its effective parents; the
# walker asks its own Host first, and crosses to another Host only when the parent above the last
# layer is not local, finding the Host that holds it with `find_owner` and the same query as its
# claim. A Host that does not answer ends the walk and is named as unreadable, never waited for;
# when every Host answers that it does not hold the Agent, the walk ends with nothing unreadable.
# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError

from base.api_contracts.host.ancestor_wire import (
    ANCESTOR_BODY_CHARS_MAX,
    ANCESTOR_CHAIN_DEADLINE_S,
    ANCESTOR_LEVELS_MAX,
    ANCESTOR_MEMORY_PEER_PATH,
    AncestorLayer,
    AncestorQuery,
    AncestorReply,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    SilentHostsError,
)
from meiva_meta_harness.agent_host.invocation.hosted_memory import (
    AncestorChain,
    UnreadableAncestor,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_owner, find_owner
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply

_log = logging.getLogger(__name__)

_JSON_MEDIA = "application/json"
_PEER_REQUEST_LIMIT = 16_384
_PEER_REPLY_LIMIT = 2 * (1 << 20)

type Answer = tuple[int, bytes, str]
type AncestorAnswer = Callable[[AncestorQuery], Awaitable[AncestorReply]]


def _error(status: int, message: str) -> Answer:
    return status, PeerErrorReply(error=message).model_dump_json().encode(), _JSON_MEDIA


@dataclass(frozen=True, slots=True)
class _Step:
    """What the Hosts answered for one Agent in the walk.

    `reply` is the answer that holds the Agent; `answered` is false when a Host that could hold it
    gave no answer, and true with no reply when every Host answered that it does not hold it."""

    reply: AncestorReply | None = None
    owner: str | None = None
    answered: bool = True


@dataclass(frozen=True, slots=True)
class HostAncestorsPeer:
    """One Host's ancestor-memory reads: its own answer, and the asks to the other Hosts."""

    node: str
    endpoints: frozenset[str]
    exchange: AgentMessagePeerExchange | None
    answer_local: AncestorAnswer

    def route_spec(self) -> tuple[str, Callable[[bytes], Coroutine[object, object, Answer]], int]:
        return ANCESTOR_MEMORY_PEER_PATH, self.receive, _PEER_REQUEST_LIMIT

    async def receive(self, raw: bytes) -> Answer:
        if len(raw) > _PEER_REQUEST_LIMIT:
            return _error(413, "ancestor request exceeds its limit")
        try:
            query = AncestorQuery.model_validate_json(raw)
        except ValidationError:
            return _error(400, "invalid ancestor memory peer request")
        if query.sender_host == self.node or query.sender_host not in self.endpoints:
            return _error(403, "ancestor request sender is not another known host")
        reply = await self.answer_local(query)
        return 200, reply.model_dump_json().encode(), _JSON_MEDIA

    # meiva:note
    # `levels` layers from `agent` itself upward, at most the wire's levels. When a Host does not
    # answer, the walk stops there and names the Agent it could not read; when every Host answers
    # and none holds the Agent, the walk ends without an unreadable layer, as does a cycle in the
    # record.
    async def chain(
        self,
        agent: UUID,
        *,
        levels: int,
        max_body_chars: int,
        deadline_s: float = ANCESTOR_CHAIN_DEADLINE_S,
    ) -> AncestorChain:
        wanted = min(levels, ANCESTOR_LEVELS_MAX)
        if wanted <= 0:
            return AncestorChain()
        body_chars = max(1, min(max_body_chars, ANCESTOR_BODY_CHARS_MAX))
        layers: list[AncestorLayer] = []
        seen: set[UUID] = set()
        unreadable: UnreadableAncestor | None = None
        current = agent
        try:
            async with asyncio.timeout(deadline_s):
                while len(layers) < wanted:
                    need = wanted - len(layers)
                    step = await self._answer(current, need, body_chars)
                    if step.reply is None:
                        if not step.answered:
                            unreadable = UnreadableAncestor(current, step.owner)
                        break
                    fresh = [layer for layer in step.reply.layers if layer.uuid not in seen]
                    layers.extend(fresh)
                    seen.update(layer.uuid for layer in fresh)
                    if len(fresh) != len(step.reply.layers):
                        break
                    if step.reply.next is None:
                        break
                    current = step.reply.next
        except TimeoutError:
            unreadable = UnreadableAncestor(current, None)
        return AncestorChain(tuple(layers), () if unreadable is None else (unreadable,))

    async def _answer(self, agent: UUID, levels: int, body_chars: int) -> _Step:
        """The answer of the Host that holds `agent`, or the reason no Host gave one."""
        query = AncestorQuery(
            agent=agent,
            levels=min(levels, ANCESTOR_LEVELS_MAX),
            max_body_chars=body_chars,
            sender_host=self.node,
        )
        try:
            local = await self.answer_local(query)
        except Exception as error:
            _log.warning("Ancestor answer of this Host failed: %s", type(error).__name__)
            return _Step(owner=self.node, answered=False)
        if local.layers:
            return _Step(reply=local, owner=self.node)
        other = self.endpoints - {self.node}
        if self.exchange is None or not other:
            return _Step()
        try:
            claimed = await find_owner(other, lambda host: self._claim(host, query))
        except SilentHostsError as error:
            _log.warning("Ancestor owners did not answer for %s: %s", agent, error)
            # With one silent Host it holds the Agent; with more, which one is not known.
            known = error.hosts[0] if len(error.hosts) == 1 else None
            return _Step(owner=known, answered=False)
        except (OSError, ValueError) as error:
            _log.warning("Ancestor owners did not answer for %s: %s", agent, type(error).__name__)
            return _Step(answered=False)
        if claimed is None:
            return _Step()
        host, reply = claimed
        return _Step(reply=reply, owner=host)

    async def _claim(self, host: str, query: AncestorQuery) -> tuple[str, AncestorReply] | None:
        assert self.exchange is not None  # noqa: S101 — only called with an exchange
        raw = await ask_owner(
            self.exchange,
            host,
            ANCESTOR_MEMORY_PEER_PATH,
            query.model_dump_json().encode(),
            limit=_PEER_REPLY_LIMIT,
        )
        reply = AncestorReply.model_validate_json(raw)
        if reply.node != host:
            raise ValueError("returned a different Host identity")
        return (host, reply) if reply.layers else None
