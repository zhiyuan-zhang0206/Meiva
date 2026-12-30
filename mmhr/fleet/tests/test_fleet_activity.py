from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.host.agents.peer_activity import HostPeerActivity
from mmhr.browser_http.contracts.fleet_activity import (
    FLEET_ACTIVITY_PEER_PATH,
    ActivityTotals,
    AgentActivitySummary,
    FailedTurnSample,
    FleetActivityPeerEnvelope,
    FleetActivityQuery,
    FleetActivitySnapshot,
    HostActivityMetrics,
    UserMessageRecord,
)
from mmhr.fleet.agents.agent_message_http import AgentMessagePeerExchange
from mmhr.fleet.fleet_activity import (
    FleetActivityPeer,
    LocalActivityArgs,
    PeerFleetActivitySnapshot,
)

_BASE = datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC)
_NOW = datetime(2026, 12, 26, 4, 0, 0, tzinfo=UTC)
_AGENT_A = UUID("0198c1a0-0000-7000-8000-000000000201")
_AGENT_B = UUID("0198c1a0-0000-7000-8000-000000000202")


def _snap(host: str, agent: UUID, ts: datetime, cost: float, turns: int) -> FleetActivitySnapshot:
    metrics = HostActivityMetrics(
        user_messages=1,
        spawned_agents=1,
        turns=turns,
        failed_turns=1,
        active_work_seconds=12.5,
        model_calls=2,
        tokens_in=100,
        tokens_out=50,
        tokens_reasoning=10,
        cache_read=20,
        cost_usd=cost,
        messages_truncated=False,
    )
    totals = ActivityTotals(
        user_messages=1,
        spawned_agents=1,
        turns=turns,
        failed_turns=1,
        active_work_seconds=12.5,
        model_calls=2,
        tokens_in=100,
        tokens_out=50,
        tokens_reasoning=10,
        cache_read=20,
        cost_usd=cost,
    )
    return FleetActivitySnapshot(
        observed_at=_NOW,
        messages=(
            UserMessageRecord(
                host=host,
                agent=agent,
                alias=11 if host == "node-a" else None,
                label="Demo",
                inbox_id=1,
                kind="user",
                principal="user:demo",
                operation_key=f"op-{host}",
                received_at=ts,
                text=f"msg-{host}",
                after_inline_question=host == "node-b",
            ),
        ),
        metrics_by_host={host: metrics},
        totals=totals,
        top_agents=(
            AgentActivitySummary(
                host=host,
                agent=agent,
                alias=None,
                label="Demo",
                user_messages=1,
                turns=turns,
                failed_turns=1,
                active_work_seconds=12.5,
                model_calls=2,
                tokens_in=100,
                tokens_out=50,
                cache_read=20,
                cost_usd=cost,
            ),
        ),
        failed_turn_samples=(
            FailedTurnSample(
                host=host,
                agent=agent,
                alias=None,
                label="Demo",
                turn_key=f"t-{host}",
                status="failed",
                started_at=ts,
                ended_at=ts,
            ),
        ),
        host_watermarks={host: _NOW},
        unavailable_hosts=(),
    )


def _peer_reply_json(base: FleetActivitySnapshot, node: str) -> bytes:
    return (
        PeerFleetActivitySnapshot(
            node=node,
            observed_at=base.observed_at,
            messages=base.messages,
            metrics_by_host=base.metrics_by_host,
            totals=base.totals,
            top_agents=base.top_agents,
            failed_turn_samples=base.failed_turn_samples,
            host_watermarks=base.host_watermarks,
            unavailable_hosts=base.unavailable_hosts,
            peer_activity=base.peer_activity,
        )
        .model_dump_json()
        .encode()
    )


def test_inline_question_signal_survives_the_peer_wire() -> None:
    with_signal = _snap("node-b", _AGENT_B, _BASE, 0.75, 5)
    peer_payload = _peer_reply_json(with_signal, "node-b")
    (after_question,) = PeerFleetActivitySnapshot.model_validate_json(peer_payload).messages
    assert after_question.after_inline_question is True

    without_signal = _snap("node-a", _AGENT_A, _BASE, 0.25, 3)
    older_shape = _peer_reply_json(without_signal, "node-a")
    (ordinary,) = PeerFleetActivitySnapshot.model_validate_json(older_shape).messages
    assert b"after_inline_question" not in older_shape
    assert ordinary.after_inline_question is False


async def test_query_cluster_merges_metrics_cursors_and_marks_offline() -> None:
    local_seen: list[LocalActivityArgs] = []
    peer_envelopes: list[FleetActivityPeerEnvelope] = []

    async def read_local(args: LocalActivityArgs) -> FleetActivitySnapshot:
        local_seen.append(args)
        return _snap("node-a", _AGENT_A, datetime(2026, 12, 26, 3, 2, tzinfo=UTC), 0.25, 3)

    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == FLEET_ACTIVITY_PEER_PATH
        peer_envelopes.append(FleetActivityPeerEnvelope.model_validate_json(request.content))
        if request.url.host == "node-c":
            raise httpx.ConnectError("offline")
        base = _snap("node-b", _AGENT_B, datetime(2026, 12, 26, 3, 1, tzinfo=UTC), 0.75, 5)
        segment = HostPeerActivity(since=_BASE, until=_NOW, observed_at=_NOW)
        base = base.model_copy(update={"peer_activity": {"node-b": segment}})
        return httpx.Response(200, content=_peer_reply_json(base, "node-b"))

    exchange = AgentMessagePeerExchange(
        lambda host: httpx.URL(f"http://{host}"),
        transport=httpx.MockTransport(handle),
    )
    peer = FleetActivityPeer(
        node="node-a",
        endpoints=frozenset({"node-a", "node-b", "node-c"}),
        exchange=exchange,
        read_local=read_local,
        clock=lambda: _NOW,
    )
    query = FleetActivityQuery(
        since=_BASE,
        since_by_host={"node-b": datetime(2026, 12, 26, 2, 0, tzinfo=UTC)},
        exclude_agents=(_AGENT_B,),
        limit_per_host=25,
        top_agents_limit=1,
        failed_turns_limit=1,
        include_peer_activity=True,
        peer_exclude_agent=101,
    )
    snapshot = await peer.query_cluster(query)

    assert len(local_seen) == 1
    assert (local_seen[0].since, local_seen[0].exclude_agents) == (_BASE, frozenset({_AGENT_B}))
    assert [m.text for m in snapshot.messages] == ["msg-node-b", "msg-node-a"]
    assert (snapshot.totals.user_messages, snapshot.totals.turns) == (2, 8)
    assert snapshot.totals.cost_usd == pytest.approx(1.0)
    assert (
        [a.host for a in snapshot.top_agents],
        [s.turn_key for s in snapshot.failed_turn_samples],
        snapshot.host_watermarks,
        snapshot.unavailable_hosts,
    ) == (["node-b"], ["t-node-a"], {"node-a": _NOW, "node-b": _NOW}, ("node-c",))
    assert peer_envelopes
    assert (local_seen[0].include_peer_activity, peer_envelopes[0].include_peer_activity) == (
        True,
        True,
    )
    assert peer_envelopes[0].peer_exclude_agent == local_seen[0].peer_exclude_agent == 101
    assert set(snapshot.peer_activity) == {"node-b"}
    assert snapshot.peer_activity["node-b"].until == snapshot.host_watermarks["node-b"]
    assert peer_envelopes[0].since_for("node-b") == datetime(2026, 12, 26, 2, 0, tzinfo=UTC)
    assert peer_envelopes[0].since_for("node-c") == _BASE


async def test_receive_checks_sender_and_rejects_nonlocal_reply() -> None:
    seen: list[LocalActivityArgs] = []

    async def read_local(args: LocalActivityArgs) -> FleetActivitySnapshot:
        seen.append(args)
        return _snap("node-b", _AGENT_B, _BASE, 0.1, 1)

    peer = FleetActivityPeer(
        node="node-b",
        endpoints=frozenset({"node-a", "node-b"}),
        exchange=None,
        read_local=read_local,
        clock=lambda: _NOW,
    )
    assert (await peer.receive(b"{bad"))[0] == 400
    assert (
        await peer.receive(
            FleetActivityPeerEnvelope(sender_host="node-x").model_dump_json().encode()
        )
    )[0] == 403
    assert (
        await peer.receive(
            FleetActivityPeerEnvelope(sender_host="node-b").model_dump_json().encode()
        )
    )[0] == 403

    env = FleetActivityPeerEnvelope(
        sender_host="node-a",
        since=_BASE,
        since_by_host={"node-b": datetime(2026, 12, 26, 2, 30, tzinfo=UTC)},
    )
    status, body, _ = await peer.receive(env.model_dump_json().encode())
    assert status == 200
    assert seen[0].since == datetime(2026, 12, 26, 2, 30, tzinfo=UTC)
    decoded = PeerFleetActivitySnapshot.model_validate_json(body)
    assert decoded.node == "node-b"

    obj_adapter = TypeAdapter(dict[str, object])
    metrics_adapter = TypeAdapter(dict[str, object])
    bad = obj_adapter.validate_json(body)
    metrics = metrics_adapter.validate_python(bad["metrics_by_host"])
    metrics["node-a"] = metrics["node-b"]
    bad["metrics_by_host"] = metrics
    with pytest.raises(ValidationError):
        _ = PeerFleetActivitySnapshot.model_validate_json(json.dumps(bad))
