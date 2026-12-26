from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from meiva_meta_harness.browser_http.contracts.user_messages import (
    USER_MESSAGES_PEER_PATH,
    UserMessageRecord,
    UserMessagesPeerEnvelope,
    UserMessagesQuery,
    UserMessagesSnapshot,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user_messages import PeerUserMessagesSnapshot, UserMessagesPeer

_NOW = datetime(2026, 12, 26, 4, 0, 0, tzinfo=UTC)
_AGENT_A = UUID("0198c1a0-0000-7000-8000-000000000201")
_AGENT_B = UUID("0198c1a0-0000-7000-8000-000000000202")


def _record(host: str, agent: UUID, inbox_id: int, ts: datetime, text: str) -> UserMessageRecord:
    return UserMessageRecord(
        host=host,
        agent=agent,
        alias=11 if agent == _AGENT_A else None,
        label="Demo",
        inbox_id=inbox_id,
        kind="user",
        principal="user:demo",
        operation_key=f"op-{host}-{inbox_id}",
        received_at=ts,
        text=text,
    )


async def test_query_cluster_passes_per_host_cursors_and_marks_offline() -> None:
    local_seen: list[tuple[datetime | None, int]] = []
    peer_envelopes: list[UserMessagesPeerEnvelope] = []

    async def read_local(since: datetime | None, limit: int) -> UserMessagesSnapshot:
        local_seen.append((since, limit))
        return UserMessagesSnapshot(
            observed_at=_NOW,
            messages=(
                _record("node-a", _AGENT_A, 1, datetime(2026, 12, 26, 3, 2, tzinfo=UTC), "a1"),
            ),
            host_watermarks={"node-a": datetime(2026, 12, 26, 3, 2, tzinfo=UTC)},
            unavailable_hosts=(),
        )

    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == USER_MESSAGES_PEER_PATH
        env = UserMessagesPeerEnvelope.model_validate_json(request.content)
        peer_envelopes.append(env)
        if request.url.host == "node-c":
            raise httpx.ConnectError("offline")
        reply = PeerUserMessagesSnapshot(
            node="node-b",
            observed_at=_NOW,
            messages=(
                _record("node-b", _AGENT_B, 2, datetime(2026, 12, 26, 3, 1, tzinfo=UTC), "b1"),
            ),
            host_watermarks={"node-b": datetime(2026, 12, 26, 3, 1, tzinfo=UTC)},
            unavailable_hosts=(),
        )
        return httpx.Response(200, content=reply.model_dump_json().encode())

    exchange = AgentMessagePeerExchange(
        lambda host: httpx.URL(f"http://{host}"),
        transport=httpx.MockTransport(handle),
    )
    peer = UserMessagesPeer(
        node="node-a",
        endpoints=frozenset({"node-a", "node-b", "node-c"}),
        exchange=exchange,
        read_local=read_local,
        clock=lambda: _NOW,
    )
    query = UserMessagesQuery(
        since=datetime(2026, 12, 26, 1, 0, tzinfo=UTC),  # time-bomb-ok: fixed fixture comparison
        since_by_host={"node-b": datetime(2026, 12, 26, 2, 0, tzinfo=UTC)},
        limit_per_host=25,
    )
    snapshot = await peer.query_cluster(query)

    assert local_seen == [(datetime(2026, 12, 26, 1, 0, tzinfo=UTC), 25)]
    assert [m.text for m in snapshot.messages] == ["b1", "a1"]
    assert snapshot.host_watermarks == {
        "node-a": datetime(2026, 12, 26, 3, 2, tzinfo=UTC),
        "node-b": datetime(2026, 12, 26, 3, 1, tzinfo=UTC),
    }
    assert snapshot.unavailable_hosts == ("node-c",)
    assert peer_envelopes
    for env in peer_envelopes:
        assert env.sender_host == "node-a"
        assert env.limit == 25
        assert env.since_for("node-b") == datetime(2026, 12, 26, 2, 0, tzinfo=UTC)
        assert env.since_for("node-c") == datetime(2026, 12, 26, 1, 0, tzinfo=UTC)


async def test_receive_checks_sender_and_uses_own_cursor() -> None:
    seen: list[datetime | None] = []

    async def read_local(since: datetime | None, _limit: int) -> UserMessagesSnapshot:
        seen.append(since)
        return UserMessagesSnapshot(
            observed_at=_NOW,
            messages=(),
            host_watermarks={"node-b": since},
            unavailable_hosts=(),
        )

    peer = UserMessagesPeer(
        node="node-b",
        endpoints=frozenset({"node-a", "node-b"}),
        exchange=None,
        read_local=read_local,
        clock=lambda: _NOW,
    )

    bad_json = await peer.receive(b"{not-json")
    assert bad_json[0] == 400

    unknown = UserMessagesPeerEnvelope(sender_host="node-x").model_dump_json().encode()
    assert (await peer.receive(unknown))[0] == 403

    self_sent = UserMessagesPeerEnvelope(sender_host="node-b").model_dump_json().encode()
    assert (await peer.receive(self_sent))[0] == 403

    ok_env = UserMessagesPeerEnvelope(
        sender_host="node-a",
        since=datetime(2026, 12, 26, 1, 0, tzinfo=UTC),  # time-bomb-ok: fixed fixture comparison
        since_by_host={"node-b": datetime(2026, 12, 26, 2, 30, tzinfo=UTC)},
    )
    status, body, _ = await peer.receive(ok_env.model_dump_json().encode())
    assert status == 200
    assert seen == [datetime(2026, 12, 26, 2, 30, tzinfo=UTC)]
    decoded = PeerUserMessagesSnapshot.model_validate_json(body)
    assert decoded.node == "node-b"
    assert decoded.host_watermarks == {"node-b": datetime(2026, 12, 26, 2, 30, tzinfo=UTC)}


def test_peer_snapshot_rejects_nonlocal_data() -> None:
    wrong_host = json.dumps(
        {
            "node": "node-b",
            "observed_at": "2026-12-26T04:00:00Z",
            "messages": [
                {
                    "host": "node-a",
                    "agent": str(_AGENT_A),
                    "alias": None,
                    "label": None,
                    "inbox_id": 1,
                    "kind": "user",
                    "principal": "user:demo",
                    "operation_key": "k",
                    "received_at": "2026-12-26T03:00:00Z",
                    "text": "x",
                }
            ],
            "host_watermarks": {"node-b": "2026-12-26T03:00:00Z"},
            "unavailable_hosts": [],
        }
    )
    with pytest.raises(ValidationError):
        _ = PeerUserMessagesSnapshot.model_validate_json(wrong_host)
