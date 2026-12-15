from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from base.host.net.peer_exchange import post_peer_bytes
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.external_agents import (
    AmbiguousAgentAliasError,
    ExternalAgentStore,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.outbox import (
    AppliedExternalInbox,
    append_sync_event,
    apply_peer_sync_batch,
    read_outbox_since,
    read_peer_cursor,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.summaries import (
    AgentSummaryInput,
    RosterRevisionHub,
    read_cluster_agent_summaries,
    upsert_local_agent_summary,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.sync_client import (
    HostSyncClient,
    PeerSyncTarget,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.sync_route import (
    HOST_SYNC_PATH,
    host_sync_peer_route,
)


def _seed_host_a(db_a: Path) -> None:
    with host_db_connection(db_a) as conn_a:
        _ = upsert_local_agent_summary(
            conn_a,
            AgentSummaryInput(
                agent_id=10,
                agent_uuid="uuid-10",
                host="host-a",
                name="AgentA",
                status="running",
                last_activity_at="2026-12-15T01:20:00Z",
                updated_at="2026-12-15T01:20:00Z",
            ),
        )
        _ = conn_a.execute(
            """
            INSERT INTO local_usage_hourly (
                host, hour_utc, provider, model, input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens, cost_usd, request_count, updated_at
            ) VALUES ('host-a', '2026-12-15T01:00:00Z', 'anthropic', 'claude-sonnet',
                      1000, 500, 300, 100, 0.12, 4, '2026-12-15T01:20:00Z')
            """
        )
        _ = append_sync_event(
            conn_a,
            kind="usage_hourly",
            entity_key="host-a:2026-12-15T01:00:00Z:anthropic:claude-sonnet",
            payload={
                "host": "host-a",
                "hour_utc": "2026-12-15T01:00:00Z",
                "provider": "anthropic",
                "model": "claude-sonnet",
                "input_tokens": 1000,
                "output_tokens": 500,
                "cache_read_tokens": 300,
                "cache_write_tokens": 100,
                "cost_usd": 0.12,
                "request_count": 4,
                "updated_at": "2026-12-15T01:20:00Z",
            },
            updated_at="2026-12-15T01:20:00Z",
        )
        _ = conn_a.execute(
            """
            INSERT INTO subscription_balances (
                provider, account, source_host, observed_at, expires_at, windows_json
            ) VALUES ('openai', 'team', 'host-a', '2026-12-15T01:15:00Z',
                      '2026-12-15T01:45:00Z', '[{"window":"session","pct":40}]')
            """
        )
        _ = append_sync_event(
            conn_a,
            kind="subscription_balance",
            entity_key="openai:team",
            payload={
                "provider": "openai",
                "account": "team",
                "source_host": "host-a",
                "observed_at": "2026-12-15T01:15:00Z",
                "expires_at": "2026-12-15T01:45:00Z",
                "windows_json": '[{"window":"session","pct":40}]',
            },
            updated_at="2026-12-15T01:15:00Z",
        )
        _ = conn_a.execute(
            """
            INSERT INTO operator_attention_spans (
                span_id, source_host, client_id, agent_id, started_at, ended_at, updated_at
            ) VALUES ('span-a1', 'host-a', 'browser-a', 10,
                      '2026-12-15T01:10:00Z', '2026-12-15T01:15:00Z', '2026-12-15T01:15:00Z')
            """
        )
        _ = append_sync_event(
            conn_a,
            kind="attention_span",
            entity_key="span-a1",
            payload={
                "span_id": "span-a1",
                "source_host": "host-a",
                "client_id": "browser-a",
                "agent_id": 10,
                "started_at": "2026-12-15T01:10:00Z",
                "ended_at": "2026-12-15T01:15:00Z",
                "updated_at": "2026-12-15T01:15:00Z",
            },
            updated_at="2026-12-15T01:15:00Z",
        )
        _ = conn_a.execute(
            """
            INSERT INTO operator_settings (key, value_json, updated_at)
            VALUES ('sidebar_mode', '"compact"', '2026-12-15T01:18:00Z')
            """
        )
        _ = append_sync_event(
            conn_a,
            kind="operator_setting",
            entity_key="sidebar_mode",
            payload={
                "key": "sidebar_mode",
                "value_json": '"compact"',
                "updated_at": "2026-12-15T01:18:00Z",
            },
            updated_at="2026-12-15T01:18:00Z",
        )


def _seed_host_b(db_b: Path) -> None:
    with host_db_connection(db_b) as conn_b:
        _ = upsert_local_agent_summary(
            conn_b,
            AgentSummaryInput(
                agent_id=20,
                agent_uuid="uuid-20",
                host="host-b",
                name="AgentB",
                status="idle",
                last_activity_at="2026-12-15T01:21:00Z",
                updated_at="2026-12-15T01:21:00Z",
            ),
        )
        _ = conn_b.execute(
            """
            INSERT INTO local_usage_hourly (
                host, hour_utc, provider, model, input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens, cost_usd, request_count, updated_at
            ) VALUES ('host-b', '2026-12-15T01:00:00Z', 'openai', 'gpt-5',
                      2000, 800, 400, 0, 0.25, 6, '2026-12-15T01:21:00Z')
            """
        )
        _ = append_sync_event(
            conn_b,
            kind="usage_hourly",
            entity_key="host-b:2026-12-15T01:00:00Z:openai:gpt-5",
            payload={
                "host": "host-b",
                "hour_utc": "2026-12-15T01:00:00Z",
                "provider": "openai",
                "model": "gpt-5",
                "input_tokens": 2000,
                "output_tokens": 800,
                "cache_read_tokens": 400,
                "cache_write_tokens": 0,
                "cost_usd": 0.25,
                "request_count": 6,
                "updated_at": "2026-12-15T01:21:00Z",
            },
            updated_at="2026-12-15T01:21:00Z",
        )
        _ = conn_b.execute(
            """
            INSERT INTO subscription_balances (
                provider, account, source_host, observed_at, expires_at, windows_json
            ) VALUES ('openai', 'team', 'host-b', '2026-12-15T01:22:00Z',
                      '2026-12-15T01:52:00Z', '[{"window":"session","pct":75}]')
            """
        )
        _ = append_sync_event(
            conn_b,
            kind="subscription_balance",
            entity_key="openai:team",
            payload={
                "provider": "openai",
                "account": "team",
                "source_host": "host-b",
                "observed_at": "2026-12-15T01:22:00Z",
                "expires_at": "2026-12-15T01:52:00Z",
                "windows_json": '[{"window":"session","pct":75}]',
            },
            updated_at="2026-12-15T01:22:00Z",
        )
        _ = conn_b.execute(
            """
            INSERT INTO operator_attention_spans (
                span_id, source_host, client_id, agent_id, started_at, ended_at, updated_at
            ) VALUES ('span-b1', 'host-b', 'browser-b', 20,
                      '2026-12-15T01:16:00Z', '2026-12-15T01:21:00Z', '2026-12-15T01:21:00Z')
            """
        )
        _ = append_sync_event(
            conn_b,
            kind="attention_span",
            entity_key="span-b1",
            payload={
                "span_id": "span-b1",
                "source_host": "host-b",
                "client_id": "browser-b",
                "agent_id": 20,
                "started_at": "2026-12-15T01:16:00Z",
                "ended_at": "2026-12-15T01:21:00Z",
                "updated_at": "2026-12-15T01:21:00Z",
            },
            updated_at="2026-12-15T01:21:00Z",
        )
        _ = conn_b.execute(
            """
            INSERT INTO operator_settings (key, value_json, updated_at)
            VALUES ('sidebar_mode', '"expanded"', '2026-12-15T01:23:00Z')
            """
        )
        _ = append_sync_event(
            conn_b,
            kind="operator_setting",
            entity_key="sidebar_mode",
            payload={
                "key": "sidebar_mode",
                "value_json": '"expanded"',
                "updated_at": "2026-12-15T01:23:00Z",
            },
            updated_at="2026-12-15T01:23:00Z",
        )


def _assert_converged(db_a: Path, db_b: Path) -> None:
    with (
        host_db_connection(db_a, read_only=True) as conn_a,
        host_db_connection(db_b, read_only=True) as conn_b,
    ):
        cursor_a = read_peer_cursor(conn_a, "host-b")
        cursor_b = read_peer_cursor(conn_b, "host-a")
        assert cursor_a.reachable is True and cursor_a.last_seq == 5
        assert cursor_b.reachable is True and cursor_b.last_seq == 5

        assert [s.agent_id for s in read_cluster_agent_summaries(conn_a)] == [20, 10]
        assert [s.agent_id for s in read_cluster_agent_summaries(conn_b)] == [20, 10]

        bal_a = conn_a.execute(
            "SELECT source_host, observed_at, windows_json FROM subscription_balances"
        ).fetchall()
        bal_b = conn_b.execute(
            "SELECT source_host, observed_at, windows_json FROM subscription_balances"
        ).fetchall()
        assert (
            bal_a
            == bal_b
            == [("host-b", "2026-12-15T01:22:00Z", '[{"window":"session","pct":75}]')]
        )

        spans_a = conn_a.execute(
            "SELECT span_id FROM operator_attention_spans ORDER BY span_id"
        ).fetchall()
        spans_b = conn_b.execute(
            "SELECT span_id FROM operator_attention_spans ORDER BY span_id"
        ).fetchall()
        assert spans_a == spans_b == [("span-a1",), ("span-b1",)]

        settings_a = conn_a.execute(
            "SELECT key, value_json, updated_at FROM operator_settings"
        ).fetchall()
        settings_b = conn_b.execute(
            "SELECT key, value_json, updated_at FROM operator_settings"
        ).fetchall()
        assert settings_a == settings_b == [("sidebar_mode", '"expanded"', "2026-12-15T01:23:00Z")]


def test_post_peer_bytes_optional_bearer_and_peer_host_headers() -> None:
    seen_headers: list[dict[str, str]] = []
    sample_token = "-".join(("cluster", "auth", "sample"))

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, stream=httpx.ByteStream(b'{"ok":true}'))

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            url = httpx.URL("http://10.0.0.10:18282/owner-local/host-sync")
            _ = await post_peer_bytes(client, url, b"{}", limit=1024)
            _ = await post_peer_bytes(
                client,
                url,
                b"{}",
                limit=1024,
                bearer_token=sample_token,
                peer_host="main-mini",
            )

    asyncio.run(_run())

    assert len(seen_headers) == 2
    assert "authorization" not in seen_headers[0]
    assert "x-meiva-peer-host" not in seen_headers[0]
    assert seen_headers[1]["authorization"] == f"Bearer {sample_token}"
    assert seen_headers[1]["x-meiva-peer-host"] == "main-mini"


async def test_two_host_partition_and_reconnect_convergence(tmp_path: Path) -> None:
    db_a = ensure_host_db(tmp_path / "host_a" / "state")
    db_b = ensure_host_db(tmp_path / "host_b" / "state")
    route_a = host_sync_peer_route(db_a, local_host="host-a")
    route_b = host_sync_peer_route(db_b, local_host="host-b")

    partitioned = True
    sample_token = "-".join(("shared", "cluster", "sample"))
    received_auth: list[tuple[str | None, str | None]] = []

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        if partitioned:
            raise httpx.ConnectError("simulated home/office network partition")
        received_auth.append(
            (request.headers.get("authorization"), request.headers.get("x-meiva-peer-host"))
        )
        assert request.url.path == HOST_SYNC_PATH
        route = route_a if request.url.host == "host-a.ts.net" else route_b
        status, body, content_type = await route.handler(request.content)
        return httpx.Response(
            status, stream=httpx.ByteStream(body), headers={"Content-Type": content_type}
        )

    now = datetime(2026, 12, 15, 1, 25, 0, tzinfo=UTC)
    hub_a, hub_b = RosterRevisionHub(), RosterRevisionHub()
    changes_a: list[tuple[str, int]] = []
    changes_b: list[tuple[str, int]] = []

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_handler)) as http_client:
        client_a = HostSyncClient(
            db_path=db_a,
            local_host="host-a",
            peers=(
                PeerSyncTarget(host="host-b", endpoint=httpx.URL("http://host-b.ts.net:18282")),
            ),
            client=http_client,
            clock=lambda: now,
            bearer_token=sample_token,
            hub=hub_a,
            on_change=lambda peer, count: changes_a.append((peer, count)),
        )
        client_b = HostSyncClient(
            db_path=db_b,
            local_host="host-b",
            peers=(
                PeerSyncTarget(host="host-a", endpoint=httpx.URL("http://host-a.ts.net:18282")),
            ),
            client=http_client,
            clock=lambda: now,
            bearer_token=sample_token,
            hub=hub_b,
            on_change=lambda peer, count: changes_b.append((peer, count)),
        )

        _seed_host_a(db_a)
        _seed_host_b(db_b)

        assert await client_a.sync_all_once() == {"host-b": 0}
        assert await client_b.sync_all_once() == {"host-a": 0}
        with host_db_connection(db_a, read_only=True) as conn_a:
            assert read_peer_cursor(conn_a, "host-b").reachable is False
            assert [s.agent_id for s in read_cluster_agent_summaries(conn_a)] == [10]

        partitioned = False
        start = time.perf_counter()
        res_a = await client_a.sync_all_once()
        res_b = await client_b.sync_all_once()
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        assert elapsed_ms < 50.0
        assert res_a == {"host-b": 5} and res_b == {"host-a": 5}
        assert changes_a == [("host-b", 5)] and changes_b == [("host-a", 5)]
        assert hub_a.revision == 1 and hub_b.revision == 1
        assert (f"Bearer {sample_token}", "host-a") in received_auth
        assert (f"Bearer {sample_token}", "host-b") in received_auth

        _assert_converged(db_a, db_b)
        assert await client_a.sync_all_once() == {"host-b": 0}
        assert await client_b.sync_all_once() == {"host-a": 0}

        stop = asyncio.Event()
        task = asyncio.create_task(client_a.run(stop))
        await asyncio.sleep(0.02)
        stop.set()
        await asyncio.wait_for(task, timeout=1.0)


def test_two_hosts_claim_alias_one_and_sync_bidirectional_coexistence(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_a = ensure_host_db(tmp_path / "host_a" / "state")
    db_b = ensure_host_db(tmp_path / "host_b" / "state")
    store = ExternalAgentStore()

    with host_db_connection(db_a) as conn_a:
        agent_a = store.claim_identity(
            conn_a,
            client_name="claude-host-a",
            label="Claude A",
            harness="claude",
            connected_host="host-a",
            now="2026-12-15T12:00:00Z",
            allocate_uuid=lambda: "uuid-host-a-1",
        )
        assert agent_a.alias == 1
        events_a, _ = read_outbox_since(conn_a, since_seq=0)

    with host_db_connection(db_b) as conn_b:
        agent_b = store.claim_identity(
            conn_b,
            client_name="codex-host-b",
            label="Codex B",
            harness="codex",
            connected_host="host-b",
            now="2026-12-15T12:00:00Z",
            allocate_uuid=lambda: "uuid-host-b-1",
        )
        assert agent_b.alias == 1
        events_b, _ = read_outbox_since(conn_b, since_seq=0)

    with host_db_connection(db_a) as conn_a:
        applied_a = apply_peer_sync_batch(
            conn_a,
            peer_host="host-b",
            events=events_b,
            latest_seq=0,
            observed_at="2026-12-15T12:01:00Z",
        )
        assert applied_a == len(events_b)
        matches_a = store.list_by_alias(conn_a, 1)
        assert {item.uuid for item in matches_a} == {"uuid-host-a-1", "uuid-host-b-1"}
        with pytest.raises(AmbiguousAgentAliasError):
            _ = store.get_by_alias(conn_a, 1)

    with host_db_connection(db_b) as conn_b:
        applied_b = apply_peer_sync_batch(
            conn_b,
            peer_host="host-a",
            events=events_a,
            latest_seq=0,
            observed_at="2026-12-15T12:01:00Z",
        )
        assert applied_b == len(events_a)
        matches_b = store.list_by_alias(conn_b, 1)
        assert {item.uuid for item in matches_b} == {"uuid-host-a-1", "uuid-host-b-1"}

    db_c = ensure_host_db(tmp_path / "host_c" / "state")
    with host_db_connection(db_c) as conn_c:
        _ = store.claim_identity(
            conn_c,
            client_name="claude-host-a",
            label="Colliding Client",
            harness="claude",
            connected_host="host-c",
            now="2026-12-15T12:02:00Z",
            allocate_uuid=lambda: "uuid-colliding-client",
        )
        conflict_events, _ = read_outbox_since(conn_c, since_seq=0)

    with caplog.at_level(logging.WARNING), host_db_connection(db_a) as conn_a:
        applied_conflict = apply_peer_sync_batch(
            conn_a,
            peer_host="host-c",
            events=conflict_events,
            latest_seq=0,
            observed_at="2026-12-15T12:03:00Z",
        )
        assert applied_conflict == len(conflict_events)
        assert store.get_by_uuid(conn_a, "uuid-colliding-client") is None
        owner = store.get_by_client_name(conn_a, "claude-host-a")
        assert owner is not None and owner.uuid == "uuid-host-a-1"
        assert "already owned by" in caplog.text


async def test_host_sync_client_emits_on_external_inbox_only_for_new_unread_rows(
    tmp_path: Path,
) -> None:
    db_a = ensure_host_db(tmp_path / "host_a" / "state")
    db_b = ensure_host_db(tmp_path / "host_b" / "state")
    route_a = host_sync_peer_route(db_a, local_host="host-a")
    store = ExternalAgentStore()
    now = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)

    with host_db_connection(db_a) as conn_a:
        agent = store.claim_identity(
            conn_a,
            client_name="ext-agent-b",
            label="Ext B",
            harness="external_mcp",
            connected_host="host-b",
            now="2026-12-15T02:00:00Z",
            allocate_uuid=lambda: "uuid-ext-b",
        )
        item, _ = store.enqueue_inbox(
            conn_a,
            agent_uuid=agent.uuid,
            from_principal="agent:uuid-10",
            from_alias=10,
            content="Wake up on host-b",
            operation_key="op-cross-1",
            now="2026-12-15T02:00:01Z",
        )
    with host_db_connection(db_b) as conn_b:
        _ = store.claim_identity(
            conn_b,
            client_name="ext-agent-b",
            label="Ext B",
            harness="external_mcp",
            connected_host="host-b",
            now="2026-12-15T02:00:00Z",
            allocate_uuid=lambda: "uuid-ext-b",
        )

    async def sync_handler(request: httpx.Request) -> httpx.Response:
        status, body, ctype = await route_a.handler(request.content)
        return httpx.Response(
            status, stream=httpx.ByteStream(body), headers={"Content-Type": ctype}
        )

    received: list[AppliedExternalInbox] = []

    def on_inbox(items: Sequence[AppliedExternalInbox]) -> None:
        received.extend(items)

    async with httpx.AsyncClient(transport=httpx.MockTransport(sync_handler)) as http_client:
        client_b = HostSyncClient(
            db_path=db_b,
            local_host="host-b",
            peers=(PeerSyncTarget("host-a", httpx.URL("http://host-a.ts.net:18282")),),
            client=http_client,
            clock=lambda: now,
            on_external_inbox=on_inbox,
        )
        assert await client_b.sync_all_once() == {"host-a": 2}
        assert len(received) == 1
        assert received[0].agent_uuid == "uuid-ext-b"
        assert received[0].content == "Wake up on host-b"
        assert received[0].operation_key == "op-cross-1"

        with host_db_connection(db_a) as conn_a:
            assert store.ack_inbox(conn_a, agent.uuid, [item.id], now="2026-12-15T02:01:00Z") == 1
        assert await client_b.sync_all_once() == {"host-a": 1}
        assert len(received) == 1
