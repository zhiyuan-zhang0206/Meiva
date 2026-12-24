"""The read of inherited memory across the Hosts that hold an Agent's ancestors."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from uuid import UUID

import httpx

from base.api_contracts.host.ancestor_wire import (
    ANCESTOR_BODY_CHARS_MAX,
    ANCESTOR_MEMORY_PEER_PATH,
    AncestorLayer,
    AncestorQuery,
    AncestorReply,
)
from meiva_meta_harness.agent_host.invocation.hosted_memory import UnreadableAncestor
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ancestors import HostAncestorsPeer
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply

type _Handle = Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]

_CHILD, _ROOT, _GRAND, _OTHER = (UUID(int=n) for n in (101, 102, 103, 104))


def _layer(
    agent: UUID, *, host: str, alias: int | None = None, label: str | None = None
) -> AncestorLayer:
    return AncestorLayer(
        uuid=agent,
        alias=alias,
        label=label,
        host=host,
        inherit_path=f"/workspaces/{agent}/memory/INHERIT.md",
        inherit_body=f"memory of {agent}",
    )


def _reply(
    node: str, layers: tuple[AncestorLayer, ...] = (), next: UUID | None = None
) -> AncestorReply:
    return AncestorReply(node=node, layers=layers, next=next)


@asynccontextmanager
async def _exchange(handle: _Handle) -> AsyncGenerator[AgentMessagePeerExchange]:
    yield AgentMessagePeerExchange(
        lambda host: httpx.URL(f"http://{host}"), transport=httpx.MockTransport(handle)
    )


def _peer(
    answer_local: Callable[[AncestorQuery], Awaitable[AncestorReply]],
    exchange: AgentMessagePeerExchange | None,
    *,
    node: str = "air",
    endpoints: frozenset[str] = frozenset({"air", "mini"}),
) -> HostAncestorsPeer:
    return HostAncestorsPeer(node, endpoints, exchange, answer_local)


async def _local_chain(query: AncestorQuery) -> AncestorReply:
    """The answer of a Host that holds `CHILD` only, so the parent above it is on another Host."""
    if query.agent == _CHILD:
        return _reply("air", (_layer(_CHILD, host="air"),), next=_ROOT)
    return _reply("air")


async def test_a_remote_owner_is_found_once_and_brings_its_consecutive_layers() -> None:
    asked: list[str] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host or "")
        query = AncestorQuery.model_validate_json(request.content)
        assert query.sender_host == "air"
        assert request.url.path == ANCESTOR_MEMORY_PEER_PATH
        if query.agent == _ROOT:
            reply = _reply(
                "mini",
                (
                    _layer(_ROOT, host="mini", alias=7, label="root"),
                    _layer(_GRAND, host="mini", alias=8),
                ),
            )
            return httpx.Response(200, content=reply.model_dump_json().encode())
        return httpx.Response(200, content=_reply("mini").model_dump_json().encode())

    async with _exchange(handle) as exchange:
        peer = _peer(_local_chain, exchange)
        chain = await peer.chain(_CHILD, levels=4, max_body_chars=1000, deadline_s=3.0)

    assert [layer.uuid for layer in chain.layers] == [_CHILD, _ROOT, _GRAND]
    assert chain.unreadable == ()
    assert asked == ["mini"]


async def test_the_same_host_answers_several_layers_in_one_reply() -> None:
    asked = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        return httpx.Response(
            200,
            content=_reply("mini", (_layer(_ROOT, host="mini"), _layer(_GRAND, host="mini")))
            .model_dump_json()
            .encode(),
        )

    async with _exchange(handle) as exchange:
        chain = await _peer(_local_chain, exchange).chain(
            _CHILD, levels=3, max_body_chars=1000, deadline_s=3.0
        )

    assert [layer.uuid for layer in chain.layers] == [_CHILD, _ROOT, _GRAND]
    assert asked == 1


async def test_a_silent_owner_leaves_its_ancestor_unreadable() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    async with _exchange(handle) as exchange:
        chain = await _peer(_local_chain, exchange).chain(
            _CHILD, levels=4, max_body_chars=1000, deadline_s=3.0
        )

    assert [layer.uuid for layer in chain.layers] == [_CHILD]
    assert chain.unreadable == (UnreadableAncestor(_ROOT, "mini"),)


async def test_hosts_that_all_answer_without_holding_the_ancestor_end_the_walk_cleanly() -> None:
    async def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_reply("mini").model_dump_json().encode())

    async with _exchange(handle) as exchange:
        chain = await _peer(_local_chain, exchange).chain(
            _CHILD, levels=4, max_body_chars=1000, deadline_s=3.0
        )

    assert [layer.uuid for layer in chain.layers] == [_CHILD]
    assert chain.unreadable == ()


async def test_an_ancestor_that_no_host_holds_ends_the_walk_without_a_missing_one() -> None:
    async def answer(query: AncestorQuery) -> AncestorReply:
        del query
        return _reply("air")

    chain = await _peer(answer, None, endpoints=frozenset({"air"})).chain(
        _CHILD, levels=2, max_body_chars=1000, deadline_s=3.0
    )

    assert chain.layers == ()
    assert chain.unreadable == ()


async def test_a_cycle_in_the_record_ends_the_walk_without_an_unreadable_layer() -> None:
    async def answer(query: AncestorQuery) -> AncestorReply:
        if query.agent == _CHILD:
            return _reply("air", (_layer(_CHILD, host="air"),), next=_ROOT)
        if query.agent == _ROOT:
            return _reply("air", (_layer(_ROOT, host="air"),), next=_CHILD)
        return _reply("air")

    chain = await _peer(answer, None, endpoints=frozenset({"air"})).chain(
        _CHILD, levels=10, max_body_chars=1000, deadline_s=3.0
    )

    assert [layer.uuid for layer in chain.layers] == [_CHILD, _ROOT]
    assert chain.unreadable == ()


async def test_the_walk_asks_for_no_more_layers_than_the_window_uses() -> None:
    queries: list[AncestorQuery] = []

    async def answer(query: AncestorQuery) -> AncestorReply:
        queries.append(query)
        if query.agent == _CHILD:
            return _reply("air", (_layer(_CHILD, host="air"),), next=_ROOT)
        return _reply("air")

    chain = await _peer(answer, None, endpoints=frozenset({"air"})).chain(
        _CHILD, levels=1, max_body_chars=12, deadline_s=3.0
    )

    assert [layer.uuid for layer in chain.layers] == [_CHILD]
    assert [(q.levels, q.max_body_chars) for q in queries] == [(1, 12)]
    assert (
        await _peer(answer, None).chain(_CHILD, levels=0, max_body_chars=12, deadline_s=3.0)
    ).layers == ()
    assert len(queries) == 1


async def test_the_walk_clips_the_body_chars_it_asks_for_to_the_wire_maximum() -> None:
    queries: list[AncestorQuery] = []

    async def answer(query: AncestorQuery) -> AncestorReply:
        queries.append(query)
        return _reply("air", (_layer(_CHILD, host="air"),))

    _ = await _peer(answer, None).chain(
        _CHILD, levels=1, max_body_chars=ANCESTOR_BODY_CHARS_MAX * 2, deadline_s=3.0
    )

    assert [q.max_body_chars for q in queries] == [ANCESTOR_BODY_CHARS_MAX]


async def test_receive_answers_a_known_other_host_and_refuses_the_rest() -> None:
    seen: list[AncestorQuery] = []

    async def answer(query: AncestorQuery) -> AncestorReply:
        seen.append(query)
        return _reply("air", (_layer(_CHILD, host="air"),))

    peer = _peer(answer, None)
    query = AncestorQuery(agent=_CHILD, levels=1, max_body_chars=100, sender_host="mini")
    status, body, _ = await peer.receive(query.model_dump_json().encode())
    assert status == 200
    assert AncestorReply.model_validate_json(body).layers[0].uuid == _CHILD
    assert [q.agent for q in seen] == [_CHILD]

    for raw, code in (
        (query.model_dump_json().encode(), 200),
        (
            AncestorQuery(agent=_CHILD, levels=1, max_body_chars=100, sender_host="air")
            .model_dump_json()
            .encode(),
            403,
        ),
        (
            AncestorQuery(agent=_CHILD, levels=1, max_body_chars=100, sender_host="stranger")
            .model_dump_json()
            .encode(),
            403,
        ),
        (b"not json", 400),
        (b" " * 20_000, 413),
    ):
        status, reply, _ = await peer.receive(raw)
        assert status == code
        if code == 403:
            assert PeerErrorReply.model_validate_json(reply).error
    assert len(seen) == 2


async def test_a_local_error_names_no_host_and_does_not_escape_the_walk() -> None:
    async def answer(query: AncestorQuery) -> AncestorReply:
        raise RuntimeError("database unreadable")

    chain = await _peer(answer, None).chain(_CHILD, levels=2, max_body_chars=1000, deadline_s=3.0)

    assert chain.layers == ()
    assert chain.unreadable == (UnreadableAncestor(_CHILD, "air"),)


async def test_a_slow_answer_is_cut_at_the_deadline() -> None:
    async def answer(query: AncestorQuery) -> AncestorReply:
        del query
        _ = await asyncio.Event().wait()
        return _reply("air")

    chain = await _peer(answer, None).chain(_CHILD, levels=2, max_body_chars=1000, deadline_s=0.05)

    assert chain.layers == ()
    assert chain.unreadable == (UnreadableAncestor(_CHILD, None),)
