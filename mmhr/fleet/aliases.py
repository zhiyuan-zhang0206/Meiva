# meiva:link mmhr/domain/peer_contract/docs/peer-contract.md
"""Claim aliases with every host of the fleet, and keep the settled ones."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

from mmhr.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasError,
    FleetAliasStore,
)
from mmhr.agent_host.invocation.host_runtime.user_views.agent_directory import (
    SilentHostsError,
)
from mmhr.domain.peer_contract.fleet_aliases import (
    FLEET_ALIAS_REQUEST,
    FleetAliasReply,
    FleetAliasRequest,
    ReadAliases,
    RecordAliases,
    ReleaseClaim,
    ReserveAlias,
    alias_to_claim,
)
from mmhr.fleet.agents.agent_message_http import AgentMessagePeerExchange
from mmhr.fleet.ask import ask_all, require_all
from mmhr.fleet.listener import PeerRoute
from mmhr.host.net.peer_exchange import FLEET_ALIASES_PEER_PATH, PeerErrorReply
from mmhr.host.net.read_snapshot import PeerRead

_LIMIT = 4 * 1024 * 1024
_JSON = "application/json"
_log = logging.getLogger(__name__)

type _Answer = tuple[int, bytes, str]


class _ContendedError(FleetAliasError):
    """Another claim holds what this one asked for."""


# The Agents of this host that the user sees and that have no alias yet.
type UnnamedAgents = Callable[[], Awaitable[Sequence[UUID]]]


# meiva:note
# Why no two Agents can get one alias, and no Agent two:
# a claim settles only after every host reserved it, and it settles on its own host first, only if
# that host still holds its reservation. Take claims A and B from hosts a and b that conflict. For
# both to settle, a must have reserved B's before A's own (afterwards it either refuses B's or
# overwrites A's), and b must have reserved A's before B's own. A reservation is overwritten only
# when it is CLAIM_TTL_S old, and every reservation of a claim is made within the few seconds in
# which all hosts must answer it. So A would have to start a CLAIM_TTL_S after B and B a
# CLAIM_TTL_S after A, which is impossible.
#
# Invariant: the Host an Agent is on has its alias, so that asking it by number finds the Agent. A
# Host claims for its own Agents and settles on itself first, and a move carries the alias, which
# the target records as it registers the Agent.
#
# Nothing polls. A Host reads its peers when it starts and whenever it claims. When a Host it found
# silent asks it something, it reads them again and claims for the Agents that wait; only two claims
# that collided wait on a timer.
class FleetAliasSync:
    """This host's side of the fleet aliases. Build it on the Host's event loop."""

    def __init__(
        self,
        store: FleetAliasStore,
        *,
        exchange: AgentMessagePeerExchange | None,
        peers: frozenset[str],
        unnamed: UnnamedAgents,
        new_claim_id: Callable[[], str],
    ) -> None:
        self.store = store
        self._exchange, self._peers = exchange, peers
        self._unnamed, self._new_claim_id = unnamed, new_claim_id
        self._wake = asyncio.Event()
        self._claiming = asyncio.Lock()
        self._lost: frozenset[str] = frozenset()
        self._refused: str | None = None
        # Two hosts that claim at once can both fail; each retries after its own delay.
        self._retry_s = 1.0 + 2.0 * sorted({store.node, *peers}).index(store.node)
        self._loop = asyncio.get_running_loop()

    def wake(self) -> None:
        """An Agent may need an alias: sync now."""
        _ = self._loop.call_soon_threadsafe(self._wake.set)

    async def alias_at_birth(self, agent: UUID) -> int | None:
        """A host alone names a newborn at once; with peers the sync does, so no birth waits
        for another host."""
        if not self._peers:
            return await self.claim_alias(agent)
        self.wake()
        return None

    async def claim_alias(self, agent: UUID) -> int:
        """The alias of `agent`, claiming one with every host when it has none."""
        async with self._claiming:
            if (alias := self.store.alias(agent)) is not None:
                return alias
            return await self._claim(agent)

    async def _claim(self, agent: UUID) -> int:
        replies = await self._every_host(ReadAliases(sender=self.store.node))
        self._require_same_members(replies)
        for reply in replies:
            await asyncio.to_thread(self.store.record, reply.settled)
        settled, reserved = await asyncio.to_thread(self.store.snapshot)
        for reply in replies:
            for owner, alias in reply.settled.items():
                if settled.get(owner) != alias:
                    raise FleetAliasError(
                        f"{reply.node} reports conflicting settled alias {alias} for Agent {owner}"
                    )
            reserved |= reply.reserved
        if agent in settled:
            await self._spread({agent: settled[agent]})
            return settled[agent]
        alias = alias_to_claim(agent, settled, reserved)
        claim = f"{self.store.node}:{self._new_claim_id()}"
        refused = _ContendedError("another claim is in progress; try again")
        if not await asyncio.to_thread(self.store.reserve, agent, alias, claim):
            raise refused
        done = False
        try:
            votes = await self._every_host(
                ReserveAlias(sender=self.store.node, agent=agent, alias=alias, claim=claim)
            )
            if not all(vote.accepted for vote in votes):
                raise refused
            done = await asyncio.to_thread(self.store.settle, claim)
            if not done:
                raise refused
        finally:
            if not done:
                await self._withdraw(claim)
        await self._spread({agent: alias})
        return alias

    async def _withdraw(self, claim: str) -> None:
        # A host that does not hear this keeps the reservation until it is too old.
        await asyncio.to_thread(self.store.release, claim)
        _ = await self._ask(ReleaseClaim(sender=self.store.node, claim=claim))

    async def _spread(self, aliases: dict[UUID, int]) -> None:
        # Settled is settled: a host that misses this copies it when it next reads its peers.
        await asyncio.to_thread(self.store.record, aliases)
        _ = await self._ask(RecordAliases(sender=self.store.node, aliases=aliases))

    def _members(self) -> tuple[str, ...]:
        return tuple(sorted({self.store.node, *self._peers}))

    def _require_same_members(self, replies: Sequence[FleetAliasReply]) -> None:
        """An alias is unique only among Hosts that all know each other."""
        mine = set(self._members())
        differences = [
            f"{lacking} lacks {', '.join(sorted(missing))}"
            for reply in replies
            for lacking, missing in (
                (reply.node, mine - set(reply.members)),
                (self.store.node, set(reply.members) - mine),
            )
            if missing
        ]
        if differences:
            raise FleetAliasError(
                "Hosts are configured with different members, so no alias can be claimed: "
                + "; ".join(sorted(set(differences)))
            )

    async def _every_host(self, request: FleetAliasRequest) -> list[FleetAliasReply]:
        try:
            return await require_all(
                self._exchange,
                self._peers,
                FLEET_ALIASES_PEER_PATH,
                FLEET_ALIAS_REQUEST.dump_json(request),
                FleetAliasReply.model_validate_json,
                limit=_LIMIT,
                log_level=logging.DEBUG,
            )
        except SilentHostsError as error:
            self._lost |= frozenset(error.hosts)
            raise FleetAliasError(f"{', '.join(error.hosts)} did not answer") from error

    async def _ask(self, request: FleetAliasRequest) -> PeerRead[FleetAliasReply]:
        return await ask_all(
            self._exchange,
            self._peers,
            FLEET_ALIASES_PEER_PATH,
            FLEET_ALIAS_REQUEST.dump_json(request),
            FleetAliasReply.model_validate_json,
            limit=_LIMIT,
            log_level=logging.DEBUG,
        )

    async def sync(self) -> float | None:
        """Copy what peers have settled, then name the Agents here that wait for an alias.

        Returns the seconds after which to try again, or None to wait for a `wake`."""
        read = await self._ask(ReadAliases(sender=self.store.node))
        self._report_lost(frozenset(read.unavailable_hosts))
        for reply in read.replies.values():
            await asyncio.to_thread(self.store.record, reply.settled)
        if read.unavailable_hosts:
            return None
        return await self._name_waiting()

    async def _name_waiting(self) -> float | None:
        try:
            for agent in await self._unnamed():
                _ = await self.claim_alias(agent)
        except _ContendedError:
            return self._retry_s
        except FleetAliasError as error:
            if str(error) != self._refused:
                _log.warning("Agents wait for an alias: %s", error)
                self._refused = str(error)
        else:
            self._refused = None
        return None

    def _report_lost(self, lost: frozenset[str]) -> None:
        # A sleeping laptop is normal: say when a peer goes and when it returns, not each time.
        for node in sorted(lost - self._lost):
            _log.warning("Fleet aliases: %s does not answer; no alias can be claimed", node)
        for node in sorted(self._lost - lost):
            _log.info("Fleet aliases: %s answers again", node)
        self._lost = lost

    async def run(self, stop: asyncio.Event, up: Callable[[], None]) -> None:
        """Sync at every wake until `stop`, and call `up` after each round that worked. Raises when
        one fails, and running again starts with a new round. A silent peer is no failure."""
        while not stop.is_set():
            self._wake.clear()
            due_s = await self.sync()
            up()
            await self._next_round(stop, due_s)

    async def _next_round(self, stop: asyncio.Event, due_s: float | None) -> None:
        """Wait for a wake or the Host stopping, at most `due_s` when one is given."""
        async with asyncio.TaskGroup() as group:
            waits = {group.create_task(stop.wait()), group.create_task(self._wake.wait())}
            _ = await asyncio.wait(waits, timeout=due_s, return_when=asyncio.FIRST_COMPLETED)
            for wait in waits:
                _ = wait.cancel()

    def route(self) -> PeerRoute:
        return PeerRoute(FLEET_ALIASES_PEER_PATH, self.receive, _LIMIT)

    async def receive(self, raw: bytes) -> _Answer:
        """A peer reads this host's aliases, or asks it to reserve, release or keep some."""
        try:
            request = FLEET_ALIAS_REQUEST.validate_json(raw)
        except ValueError:
            error = PeerErrorReply(error="invalid fleet alias request")
            return 400, error.model_dump_json().encode(), _JSON
        self._heard_from(request.sender)
        accepted = True
        match request:
            case ReserveAlias(agent=agent, alias=alias, claim=claim):
                accepted = await asyncio.to_thread(self.store.reserve, agent, alias, claim)
            case ReleaseClaim(claim=claim):
                await asyncio.to_thread(self.store.release, claim)
            case RecordAliases(aliases=aliases):
                await asyncio.to_thread(self.store.record, aliases)
            case ReadAliases():
                pass
        settled, reserved = await asyncio.to_thread(self.store.snapshot)
        reply = FleetAliasReply(
            node=self.store.node,
            members=self._members(),
            settled=settled,
            reserved=reserved,
            accepted=accepted,
        )
        return 200, reply.model_dump_json().encode(), _JSON

    def _heard_from(self, node: str) -> None:
        """Sync again when a Host that had not answered asks: what it has settled was never read,
        and Agents here may wait for it."""
        if node not in self._lost:
            return
        self._lost -= {node}
        _log.info("Fleet aliases: %s answers again", node)
        self.wake()
