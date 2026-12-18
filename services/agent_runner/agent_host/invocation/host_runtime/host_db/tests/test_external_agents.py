from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.inbox.host_write import OperationKeyConflictError
from base.api_contracts.ask import AnswerQuestions, AskBatch, AskQuestion, QuestionResult
from base.api_contracts.question import (
    ChoiceQuestion,
    QuestionAnswer,
    QuestionOption,
    QuestionType,
    TextQuestion,
)
from base.host.boundary.untyped import object_sequence
from services.agent_runner.agent_host.invocation.host_runtime.host_db.external_agents import (
    AmbiguousAgentAliasError,
    ExternalAgentStore,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.outbox import (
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
        with pytest.raises(ValueError, match="non-empty label"):
            _ = store.claim_identity(
                conn,
                client_name="claude-duet",
                label="   ",
                harness="claude_duet",
                connected_host="mini",
                now="2026-12-15T12:00:00Z",
                allocate_uuid=lambda: next(ids),
            )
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
        assert reclaimed.alias == 1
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


def test_update_label_validation_and_peer_sync(tmp_path: Path) -> None:
    db_a = ensure_host_db(tmp_path / "mini" / "state")
    db_b = ensure_host_db(tmp_path / "air" / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009020"))

    with host_db_connection(db_a) as conn:
        created = store.claim_identity(
            conn,
            client_name="codex-ext",
            label="Codex Initial",
            harness="codex",
            connected_host="mini",
            now="2026-12-15T12:00:00Z",
            allocate_uuid=lambda: agent_uuid,
        )
        renamed = store.update_label(
            conn,
            agent_uuid=created.uuid,
            label="  Codex Renamed  ",
            now="2026-12-15T12:01:00Z",
        )
        assert renamed.label == "Codex Renamed"
        assert renamed.last_seen_at == "2026-12-15T12:01:00Z"

        cleared = store.update_label(
            conn, agent_uuid=created.uuid, label="   ", now="2026-12-15T12:01:30Z"
        )
        assert cleared.label == ""
        _ = store.update_label(
            conn, agent_uuid=created.uuid, label="Codex Renamed", now="2026-12-15T12:02:00Z"
        )
        with pytest.raises(KeyError):
            _ = store.update_label(
                conn, agent_uuid="missing-uuid", label="Valid", now="2026-12-15T12:01:00Z"
            )
        events, _ = read_outbox_since(conn, since_seq=0)

    with host_db_connection(db_b) as conn_b:
        _ = apply_peer_sync_batch(
            conn_b,
            peer_host="mini",
            events=events,
            latest_seq=0,
            observed_at="2026-12-15T12:06:00Z",
        )
        synced_agent = store.get_by_uuid(conn_b, agent_uuid)
        assert synced_agent is not None
        assert synced_agent.label == "Codex Renamed"


def _sample_ask_batch() -> AskBatch:
    return AskBatch(
        questions=[
            AskQuestion(
                title="Target environment",
                content="Where should this deploy?",
                question=ChoiceQuestion(
                    type=QuestionType.SINGLE_SELECT,
                    options=[
                        QuestionOption(id="staging", label="Staging"),
                        QuestionOption(id="prod", label="Production"),
                    ],
                ),
            ),
            AskQuestion(
                title="Feature flags",
                question=ChoiceQuestion(
                    type=QuestionType.MULTI_SELECT,
                    options=[
                        QuestionOption(id="fast", label="Fast path"),
                        QuestionOption(id="audit", label="Audit log"),
                    ],
                ),
            ),
            AskQuestion(
                title="Release note",
                question=TextQuestion(type=QuestionType.TEXT, note_suggestion="Optional summary"),
            ),
            AskQuestion(title="Extra check", question=TextQuestion(type=QuestionType.TEXT)),
        ]
    )


def _assert_answer_inbox(
    conn: sqlite3.Connection,
    store: ExternalAgentStore,
    agent_uuid: str,
    inbox_id: int,
    q_single: int,
    q_multi: int,
    q_text: int,
) -> None:
    inbox_items = store.read_inbox(conn, agent_uuid, unread_only=True)
    assert len(inbox_items) == 1
    assert inbox_items[0].id == inbox_id
    assert inbox_items[0].from_principal == "user"
    assert f'Re: question #{q_single} "Target environment"' in inbox_items[0].content
    assert f'Re: question #{q_multi} "Feature flags"' in inbox_items[0].content
    assert (
        f'Re: question #{q_text} "Release note"\n\nSkipped by the user.' in inbox_items[0].content
    )


def test_external_questions_ask_close_answer_and_idempotency(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009030"))
    asked_at = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    batch = _sample_ask_batch()

    with host_db_connection(db_path) as conn:
        res1 = store.ask_questions(
            conn, agent_uuid=agent_uuid, body=batch, operation_key="ask-1", now=asked_at
        )
        res2 = store.ask_questions(
            conn, agent_uuid=agent_uuid, body=batch, operation_key="ask-1", now=asked_at
        )
        assert res2.ids == res1.ids
        assert len(res1.ids) == 4

        q_single, q_multi, q_text, q_withdraw = res1.ids
        store.close_question(
            conn, agent_uuid=agent_uuid, question_id=q_withdraw, now="2026-12-15T12:01:00Z"
        )
        store.close_question(
            conn, agent_uuid=agent_uuid, question_id=q_withdraw, now="2026-12-15T12:01:30Z"
        )
        assert [q.id for q in store.list_open_questions(conn, agent_uuid)] == [
            q_single,
            q_multi,
            q_text,
        ]

        stale = store.answer_questions(
            conn,
            agent_uuid=agent_uuid,
            body=AnswerQuestions(
                expected_ids=[q_single, q_multi],
                results=[
                    QuestionResult(id=q_single, skip=True),
                    QuestionResult(id=q_multi, skip=True),
                ],
            ),
            operation_key="ans-stale",
            now="2026-12-15T12:02:00Z",
        )
        assert isinstance(stale, list)
        assert [q.id for q in stale] == [q_single, q_multi, q_text]

        answer_body = AnswerQuestions(
            expected_ids=[q_single, q_multi, q_text],
            results=[
                QuestionResult(
                    id=q_single,
                    answer=QuestionAnswer(option_ids=["staging"], comment="Start safely"),
                ),
                QuestionResult(id=q_multi, reply="1,2\nEnable both"),
                QuestionResult(id=q_text),
            ],
        )
        ans_res = store.answer_questions(
            conn,
            agent_uuid=agent_uuid,
            body=answer_body,
            operation_key="ans-1",
            now="2026-12-15T12:03:00Z",
        )
        assert isinstance(ans_res, tuple)
        inbox_id, inserted = ans_res
        assert inserted is True
        assert store.list_open_questions(conn, agent_uuid) == []

        replay_res = store.answer_questions(
            conn,
            agent_uuid=agent_uuid,
            body=answer_body,
            operation_key="ans-1",
            now="2026-12-15T12:03:05Z",
        )
        assert replay_res == (inbox_id, False)
        _assert_answer_inbox(conn, store, agent_uuid, inbox_id, q_single, q_multi, q_text)


def test_external_questions_conflicts_and_open_cap(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009031"))
    asked_at = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)

    with host_db_connection(db_path) as conn:
        with pytest.raises(ValueError, match="Other is not an option"):
            _ = store.ask_questions(
                conn,
                agent_uuid=agent_uuid,
                body=AskBatch(
                    questions=[
                        AskQuestion(
                            title="Legacy",
                            question=ChoiceQuestion(
                                type=QuestionType.SINGLE_SELECT,
                                options=[QuestionOption(id="a", label="A")],
                                allow_other=True,
                            ),
                        )
                    ]
                ),
                operation_key="ask-bad-other",
                now=asked_at,
            )

        res1 = store.ask_questions(
            conn,
            agent_uuid=agent_uuid,
            body=AskBatch(
                questions=[
                    AskQuestion(title="First", question=TextQuestion(type=QuestionType.TEXT))
                ]
            ),
            operation_key="ask-conflict",
            now=asked_at,
        )
        qid = res1.ids[0]
        with pytest.raises(OperationKeyConflictError):
            _ = store.ask_questions(
                conn,
                agent_uuid=agent_uuid,
                body=AskBatch(
                    questions=[
                        AskQuestion(title="Other", question=TextQuestion(type=QuestionType.TEXT))
                    ]
                ),
                operation_key="ask-conflict",
                now=asked_at,
            )
        with pytest.raises(KeyError):
            store.close_question(
                conn, agent_uuid=agent_uuid, question_id=999999, now="2026-12-15T12:01:30Z"
            )
        ans = store.answer_questions(
            conn,
            agent_uuid=agent_uuid,
            body=AnswerQuestions(expected_ids=[qid], results=[QuestionResult(id=qid, skip=True)]),
            operation_key="ans-conflict",
            now="2026-12-15T12:02:00Z",
        )
        assert isinstance(ans, tuple)
        with pytest.raises(OperationKeyConflictError):
            _ = store.answer_questions(
                conn,
                agent_uuid=agent_uuid,
                body=AnswerQuestions(
                    expected_ids=[qid], results=[QuestionResult(id=qid, reply="later")]
                ),
                operation_key="ans-conflict",
                now="2026-12-15T12:02:10Z",
            )
        with pytest.raises(ValueError, match="already resolved"):
            store.close_question(
                conn, agent_uuid=agent_uuid, question_id=qid, now="2026-12-15T12:02:20Z"
            )

        thirty_two = AskBatch(
            questions=[
                AskQuestion(title=f"Q{idx}", question=TextQuestion(type=QuestionType.TEXT))
                for idx in range(32)
            ]
        )
        capped = store.ask_questions(
            conn, agent_uuid=agent_uuid, body=thirty_two, operation_key="ask-32", now=asked_at
        )
        assert len(capped.ids) == 32
        with pytest.raises(ValueError, match="Too many open questions"):
            _ = store.ask_questions(
                conn,
                agent_uuid=agent_uuid,
                body=AskBatch(
                    questions=[
                        AskQuestion(title="Q33", question=TextQuestion(type=QuestionType.TEXT))
                    ]
                ),
                operation_key="ask-33",
                now=asked_at,
            )


def test_claim_identity_allocates_smallest_unused_alias(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    uuids = iter(
        (
            str(UUID("0190a000-0000-7000-8000-000000009101")),
            str(UUID("0190a000-0000-7000-8000-000000009102")),
        )
    )
    with host_db_connection(db_path) as conn:
        _ = conn.execute(
            "INSERT INTO local_agent_summary (agent_id, agent_uuid, host, updated_at) "
            "VALUES (1, 'local-1', 'mini', '2026-12-15T12:00:00Z')"
        )
        _ = conn.execute(
            "INSERT INTO peer_agent_summary_cache (agent_id, agent_uuid, host, updated_at, synced_at) "
            "VALUES (2, 'peer-2', 'air', '2026-12-15T12:00:00Z', '2026-12-15T12:00:00Z')"
        )
        first = store.claim_identity(
            conn,
            client_name="client-one",
            label="One",
            harness="claude",
            connected_host="mini",
            now="2026-12-15T12:01:00Z",
            allocate_uuid=lambda: next(uuids),
        )
        assert first.alias == 3

        second = store.claim_identity(
            conn,
            client_name="client-two",
            label="Two",
            harness="codex",
            connected_host="mini",
            now="2026-12-15T12:02:00Z",
            allocate_uuid=lambda: next(uuids),
            used_aliases=(4, 5),
        )
        assert second.alias == 6

        reclaimed = store.claim_identity(
            conn,
            client_name="client-one",
            label="One Updated",
            harness="claude",
            connected_host="air",
            now="2026-12-15T12:03:00Z",
            allocate_uuid=lambda: next(uuids),
        )
        assert (reclaimed.uuid, reclaimed.alias) == (first.uuid, 3)
        assert reclaimed.label == "One Updated"
        assert reclaimed.connected_host == "air"


def test_external_agents_allows_shared_alias(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    with host_db_connection(db_path) as conn:
        info: dict[str, int] = {}
        for row in object_sequence(conn.execute("PRAGMA table_info(external_agents)").fetchall()):
            match row:
                case (object(), str() as col_name, object(), object(), object(), int() as pk) if (
                    not isinstance(pk, bool)
                ):
                    info[col_name] = pk
                case _:
                    pass
        assert (info["uuid"], info["alias"]) == (1, 0)
        _ = conn.execute(
            "INSERT INTO external_agents (uuid, alias, client_name, label, harness, connected_host, "
            "status, last_seen_at, created_at) VALUES ('uuid-1', 1, 'client-1', "
            "'One', 'codex', 'mini', 'online', '2026-12-15T12:00:00Z', '2026-12-15T12:00:00Z')"
        )
        _ = conn.execute(
            "INSERT INTO external_agents (uuid, alias, client_name, label, harness, connected_host, "
            "status, last_seen_at, created_at, metadata_json) VALUES ('uuid-2', 1, 'peer-client-2', "
            "'Peer Two', 'codex', 'air', 'online', '2026-12-15T12:06:00Z', '2026-12-15T12:06:00Z', '{}')"
        )
        assert [m.uuid for m in store.list_by_alias(conn, 1)] == ["uuid-1", "uuid-2"]
        with pytest.raises(AmbiguousAgentAliasError) as exc_info:
            _ = store.get_by_alias(conn, 1)
        err = exc_info.value
        assert err.alias == 1 and len(err.candidates) == 2
        assert "uuid-1" in str(err) and "uuid-2" in str(err) and "UUID" in str(err)


def test_principal_identity_binding_upsert_and_lookup(tmp_path: Path) -> None:
    db_path = ensure_host_db(tmp_path / "state")
    store = ExternalAgentStore()
    with host_db_connection(db_path) as conn:
        assert store.get_principal_identity(conn, "oauth:client-1") is None
        store.bind_principal_identity(
            conn, principal="oauth:client-1", agent_uuid="uuid-1", now="2026-12-15T12:00:00Z"
        )
        assert store.get_principal_identity(conn, "oauth:client-1") == "uuid-1"
        store.bind_principal_identity(
            conn, principal="oauth:client-1", agent_uuid="uuid-2", now="2026-12-15T12:05:00Z"
        )
        assert store.get_principal_identity(conn, "oauth:client-1") == "uuid-2"


def test_external_inbox_quote_syncs(tmp_path: Path) -> None:
    db_a = ensure_host_db(tmp_path / "a")
    db_b = ensure_host_db(tmp_path / "b")
    store = ExternalAgentStore()
    quote_json = (
        '{"source_item_id":"host-live:ext-q-1:0:1:1","role":"assistant","text":"Earlier reply"}'
    )
    with host_db_connection(db_a) as conn_a:
        ext = store.claim_identity(
            conn_a,
            client_name="claude-quote",
            label="Duet",
            harness="claude_duet",
            connected_host="mini",
            now="2026-12-16T00:00:00Z",
            allocate_uuid=lambda: "ext-q-1",
            used_aliases=set(),
        )
        item, created = store.enqueue_inbox(
            conn_a,
            agent_uuid=ext.uuid,
            from_principal="user",
            from_alias=None,
            content="Follow up",
            operation_key="op-quote-1",
            now="2026-12-16T00:01:00Z",
            quote_json=quote_json,
        )
        assert created is True
        assert item.quote_json == quote_json
        events, latest_seq = read_outbox_since(conn_a, since_seq=0, limit=50)

    with host_db_connection(db_b) as conn_b:
        _ = apply_peer_sync_batch(
            conn_b,
            peer_host="mini",
            events=events,
            latest_seq=latest_seq,
            observed_at="2026-12-16T00:02:00Z",
        )
        synced_items = store.read_inbox(conn_b, ext.uuid, unread_only=False)
        assert len(synced_items) == 1
        assert synced_items[0].quote_json == quote_json
