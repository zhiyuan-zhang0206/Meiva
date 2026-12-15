from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from uuid import UUID

from services.agent_runner.agent_host.invocation.owner_runtime.host_db.external_agents import (
    ExternalAgentStore,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db.outbox import (
    apply_peer_sync_batch,
    read_outbox_since,
)


def test_external_agent_identity_inbox_replies_and_peer_sync(tmp_path: Path) -> None:
    state_a = tmp_path / "mini" / "state"
    state_b = tmp_path / "air" / "state"
    db_a = ensure_host_db(state_a)
    db_b = ensure_host_db(state_b)
    store = ExternalAgentStore()
    ids = iter(
        (
            str(UUID("0190a000-0000-7000-8000-000000009001")),
            str(UUID("0190a000-0000-7000-8000-000000009002")),
        )
    )

    with host_db_connection(db_a) as conn:
        first = store.claim_identity(
            conn,
            client_name="claude-duet",
            label="Claude Duet",
            harness="claude_duet",
            connected_host="mini",
            now="2026-12-15T12:00:00Z",
            allocate_uuid=lambda: next(ids),
        )
        reclaimed = store.claim_identity(
            conn,
            client_name="claude-duet",
            label="Claude Duet",
            harness="claude_duet",
            connected_host="air",
            now="2026-12-15T12:01:00Z",
            allocate_uuid=lambda: next(ids),
        )
        assert (reclaimed.alias, reclaimed.uuid) == (first.alias, first.uuid)
        assert reclaimed.alias >= 9000
        assert reclaimed.connected_host == "air"

        item, created = store.enqueue_inbox(
            conn,
            agent_uuid=first.uuid,
            from_principal="agent:0190a000-0000-7000-8000-000000000405",
            from_alias=405,
            content="Please review an earlier PR",
            operation_key="op-inbox-1",
            now="2026-12-15T12:02:00Z",
        )
        dup_item, dup_created = store.enqueue_inbox(
            conn,
            agent_uuid=first.uuid,
            from_principal="agent:0190a000-0000-7000-8000-000000000405",
            from_alias=405,
            content="Please review an earlier PR",
            operation_key="op-inbox-1",
            now="2026-12-15T12:02:00Z",
        )
        assert created is True and dup_created is False
        assert dup_item.id == item.id

        reply = store.post_reply(
            conn,
            agent_uuid=first.uuid,
            inbox_id=item.id,
            content="Reviewed and approved",
            reply_key="reply-1",
            now="2026-12-15T12:03:00Z",
        )
        assert store.ack_inbox(conn, first.uuid, [item.id], now="2026-12-15T12:04:00Z") == 1
        assert store.read_inbox(conn, first.uuid, unread_only=True) == ()

        fixture_hmac = sha256(b"fixture-hook").hexdigest()
        _ = store.create_subscription(
            conn,
            subscription_id="sub-1",
            agent_uuid=first.uuid,
            event_types=("inbox_message",),
            delivery_mode="webhook",
            webhook_url="https://example.com/hook",
            hmac_secret=fixture_hmac,
            now="2026-12-15T12:05:00Z",
        )
        events, head = read_outbox_since(conn, since_seq=0)
        assert head > 0

    with host_db_connection(db_b) as conn_b:
        applied = apply_peer_sync_batch(
            conn_b,
            peer_host="mini",
            events=events,
            latest_seq=0,
            observed_at="2026-12-15T12:06:00Z",
        )
        assert applied == len(events)
        synced = store.get_by_alias(conn_b, first.alias)
        assert synced is not None and synced.uuid == first.uuid and synced.connected_host == "air"
        assert len(store.read_inbox(conn_b, first.uuid, unread_only=False)) == 1
        latest_reply = store.read_latest_reply(conn_b, first.uuid)
        assert latest_reply is not None and latest_reply.content == reply.content
        assert len(store.list_subscriptions(conn_b, agent_uuid=first.uuid)) == 1


def test_oauth_client_code_and_token_lifecycle(tmp_path: Path) -> None:
    db = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    with host_db_connection(db) as conn:
        client = store.register_oauth_client(
            conn,
            client_id="client-1",
            client_name="Claude Duet",
            redirect_uris=("https://claude.ai/api/mcp/auth_callback",),
            now="2026-12-15T12:00:00Z",
        )
        loaded = store.get_oauth_client(conn, client.client_id)
        assert loaded == client

        store.issue_auth_code(
            conn,
            code_hash="codehash-1",
            client_id="client-1",
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            code_challenge="challenge-1",
            code_challenge_method="S256",
            scope="mcp:cluster",
            expires_at=1000.0,
        )
        consumed = store.consume_auth_code(
            conn,
            code_hash="codehash-1",
            client_id="client-1",
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            now_ts=500.0,
        )
        assert consumed == ("challenge-1", "S256", "mcp:cluster")
        assert (
            store.consume_auth_code(
                conn,
                code_hash="codehash-1",
                client_id="client-1",
                redirect_uri="https://claude.ai/api/mcp/auth_callback",
                now_ts=500.0,
            )
            is None
        )

        fixture_digest = sha256(b"fixture-access").hexdigest()
        kind_access = "access"
        store.store_token(
            conn,
            token_hash=fixture_digest,
            token_kind=kind_access,
            client_id="client-1",
            scope="mcp:cluster",
            expires_at=2000.0,
            now="2026-12-15T12:00:00Z",
        )
        assert store.verify_token(
            conn, token_hash=fixture_digest, token_kind=kind_access, now_ts=1500.0
        ) == (
            "client-1",
            "mcp:cluster",
        )
        store.revoke_token(conn, token_hash=fixture_digest)
        assert (
            store.verify_token(
                conn, token_hash=fixture_digest, token_kind=kind_access, now_ts=1500.0
            )
            is None
        )
