import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import psycopg
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.types.json import Jsonb

from agent.hooks.repair import dangling_tool_pairing_repairs
from base.agents.history.checkpoint import load_checkpoint_messages
from base.api_contracts.agent_contract import GatewayUnavailable
from base.db import Database
from gateway.tests.auth.gateway_config import GatewayTestClient
from gateway.tests.auth.sdk_transport import AppTransport
from gateway.tests.lifecycle.creation.test_guarded_creation import HEADERS, PATH
from gateway.tests.lifecycle.creation.test_guarded_creation import client as client
from gateway.tests.lifecycle.creation.test_guarded_creation import runner as runner
from gateway.tests.lifecycle.creation.test_sdk_strong_creation import sdk
from gateway.tests.lifecycle.creation.test_sdk_strong_creation import wire as wire


def _checkpoint(
    conn: psycopg.Connection, agent_id: int, checkpoint_id: str, *, checkpoint_ns: str = ""
) -> None:
    conn.execute(
        "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata) "
        "VALUES (%s,%s,%s,%s,%s)",
        (str(agent_id), checkpoint_ns, checkpoint_id, Jsonb({"channel_versions": {}}), Jsonb({})),
    )
    conn.commit()


@pytest.mark.parametrize("source_change", ["advanced", "empty"])
def test_sdk_fork_lost_response_retains_original_child_and_checkpoint(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    wire: AppTransport,
    source_change: str,
) -> None:
    parent = client.post(
        PATH,
        json={
            "machine": "local-test",
            "config": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
        },
        headers={**HEADERS, "Idempotency-Key": "parent"},
    )
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    _checkpoint(db_conn, parent_id, "original-checkpoint")
    wire.losing_responses = True
    with pytest.raises(GatewayUnavailable):
        sdk(fork_from=parent_id, idempotency_key="fork-intent")
    lost_attempts = len(wire.requests)
    assert lost_attempts > 1
    wire.losing_responses = False
    row = db_conn.execute(
        "SELECT id, fork_source_agent_id, fork_source_checkpoint_id, last_launch_attempt_id "
        "FROM agents_meta WHERE fork_source_agent_id=%s",
        (parent_id,),
    ).fetchone()
    assert row is not None
    child_id, source_id, checkpoint_id, attempt_id = row
    assert (source_id, checkpoint_id) == (parent_id, "original-checkpoint")
    # meiva:note
    # The source moves on (a later checkpoint) or loses its checkpoints altogether, which
    # would refuse a fresh fork at preflight; the replay must still return the original child.
    if source_change == "advanced":
        _checkpoint(db_conn, parent_id, "later-checkpoint")
    else:
        db_conn.execute("DELETE FROM checkpoints WHERE thread_id=%s", (str(parent_id),))
        db_conn.commit()
    assert sdk(fork_from=parent_id, idempotency_key="fork-intent") == child_id

    assert len(wire.requests) == lost_attempts + 1
    assert len(wire.distinct()) == 1
    assert db_conn.execute(
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s", (str(child_id),)
    ).fetchall() == [("original-checkpoint",)]
    assert db_conn.execute(
        "SELECT kind FROM inbound_messages WHERE agent_id=%s ORDER BY id", (child_id,)
    ).fetchall() == [("fork",), ("chat",)]
    assert db_conn.execute(
        "SELECT launch_attempt_id FROM agent_creation_snapshots WHERE agent_id=%s", (child_id,)
    ).fetchone() == (attempt_id,)
    assert db_conn.execute("SELECT count(*) FROM agents").fetchone() == (2,)
    assert db_conn.execute(
        "SELECT count(*) FROM audit_events WHERE event_name='fork'"
    ).fetchone() == (1,)


def test_keyed_fork_uses_the_latest_root_checkpoint(
    client: GatewayTestClient, db_conn: psycopg.Connection, wire: AppTransport
) -> None:
    parent = client.post(
        PATH,
        json={
            "machine": "local-test",
            "config": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
        },
        headers={**HEADERS, "Idempotency-Key": "parent"},
    )
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    _checkpoint(db_conn, parent_id, "root-checkpoint")
    _checkpoint(db_conn, parent_id, "zz-subgraph-checkpoint", checkpoint_ns="subgraph")

    child_id = sdk(fork_from=parent_id, idempotency_key="root-fork")

    assert db_conn.execute(
        "SELECT fork_source_checkpoint_id FROM agents_meta WHERE id = %s", (child_id,)
    ).fetchone() == ("root-checkpoint",)
    assert db_conn.execute(
        "SELECT checkpoint_ns, checkpoint_id FROM checkpoints WHERE thread_id = %s",
        (str(child_id),),
    ).fetchall() == [("", "root-checkpoint")]


def _native_tool_checkpoint(db_url: str, source: int) -> str:
    call = AIMessage(
        id="parent-ai",
        content="",
        tool_calls=[
            {
                "name": "execute_code",
                "args": {"code": "print(1)"},
                "id": "parent-call",
                "type": "tool_call",
            }
        ],
    )
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "aa-mid-tool"
    checkpoint["channel_values"] = {"messages": [call]}
    checkpoint["channel_versions"] = {"messages": "1"}
    with PostgresSaver.from_conn_string(db_url) as saver:
        _ = saver.put(
            {"configurable": {"thread_id": str(source), "checkpoint_ns": ""}},
            checkpoint,
            {},
            {"messages": "1"},
        )
    return checkpoint["id"]


def _wait_for_birth_lock(conn: psycopg.Connection) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        _ = conn.execute("SELECT pg_stat_clear_snapshot()")
        row = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
            "WHERE datname = current_database() AND query LIKE 'SELECT id FROM agents_meta%FOR NO KEY UPDATE' "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
        ).fetchone()
        if row == (True,):
            return
        time.sleep(0.01)
    raise AssertionError("fork birth did not reach the source lock")


def test_keyed_native_fork_pins_mid_tool_checkpoint_while_parent_advances(
    client: GatewayTestClient,
    db_conn: psycopg.Connection,
    db_url: str,
    database: Database,
    wire: AppTransport,
) -> None:
    source = sdk(idempotency_key="native-source")
    old = _native_tool_checkpoint(db_url, source)
    _ = db_conn.execute("SELECT id FROM agents_meta WHERE id=%s FOR NO KEY UPDATE", (source,))

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            client.post,
            PATH,
            json={"machine": "local-test", "fork_from": source},
            headers={**HEADERS, "Idempotency-Key": "native-mid-tool"},
        )
        try:
            _wait_for_birth_lock(db_conn)
            _checkpoint(db_conn, source, "zz-parent-advanced")
        finally:
            db_conn.rollback()
        response = future.result(timeout=10)
    assert response.status_code == 201, response.text
    child = response.json()["id"]
    assert db_conn.execute(
        "SELECT fork_source_kind, fork_source_checkpoint_id FROM agents_meta WHERE id=%s", (child,)
    ).fetchone() == ("native", old)

    history = load_checkpoint_messages(database, child)
    assert len(history) == 1 and isinstance(history[0], AIMessage)
    repairs = dangling_tool_pairing_repairs([history[0]], created_at=datetime.now(UTC))
    results = [message for message in repairs if isinstance(message, ToolMessage)]
    assert len(results) == 1 and results[0].tool_call_id == "parent-call"
    assert str(results[0].content).startswith("[interrupted:")
    assert db_conn.execute(
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s ORDER BY checkpoint_id",
        (str(source),),
    ).fetchall() == [(old,), ("zz-parent-advanced",)]
