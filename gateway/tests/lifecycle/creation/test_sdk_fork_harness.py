from __future__ import annotations

import psycopg
import pytest
from psycopg.types.json import Jsonb

import meiva.agents
from base.api_contracts.agent_contract import ForkHarnessMismatch
from base.packages.tests.model_catalog import model_catalog as model_catalog
from gateway.tests.auth.sdk_transport import AppTransport
from gateway.tests.lifecycle.creation.test_guarded_creation import client as client
from gateway.tests.lifecycle.creation.test_guarded_creation import runner as runner
from gateway.tests.lifecycle.creation.test_sdk_strong_creation import sdk
from gateway.tests.lifecycle.creation.test_sdk_strong_creation import wire as wire
from gateway.tests.support.runner_ops.ops_stub import RunnerOps
from meiva.tests.fixtures.model_owner import model_installation as model_installation
from meiva.tests.fixtures.model_owner import sdk_model_owner as sdk_model_owner
from meiva.tests.fixtures.sdk import sdk_environment as sdk_environment


def _checkpoint(conn: psycopg.Connection, agent_id: int) -> None:
    conn.execute(
        "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint, metadata) "
        "VALUES (%s, %s, %s, %s)",
        (str(agent_id), "ckpt-1", Jsonb({"channel_versions": {}}), Jsonb({})),
    )
    conn.commit()


def _harness(conn: psycopg.Connection, agent_id: int) -> str:
    row = conn.execute("SELECT harness FROM agents_meta WHERE id=%s", (agent_id,)).fetchone()
    assert row is not None
    return row[0]


def test_sdk_fork_without_a_harness_keeps_the_source_harness(
    wire: AppTransport, db_conn: psycopg.Connection, sdk_environment: object
) -> None:
    source = meiva.agents.spawn(
        prompt="one goal",
        machine="local-test",
        config_overlay={"harness": "meiva"},
    )
    _checkpoint(db_conn, source)
    child = meiva.agents.spawn(
        fork_from=source,
        machine="local-test",
    )
    assert _harness(db_conn, source) == "meiva"
    assert _harness(db_conn, child) == "meiva"
    assert len(wire.requests) == 2


@pytest.mark.usefixtures("sdk_model_owner")
def test_sdk_fork_of_an_external_harness_keeps_the_source_harness_and_config(
    wire: AppTransport,
    runner: object,
    db_conn: psycopg.Connection,
    sdk_environment: object,
) -> None:
    from gateway.tests.support.runner_ops.ops_stub import RunnerOps

    assert isinstance(runner, RunnerOps)
    source = meiva.agents.spawn(
        prompt="one goal",
        machine="local-test",
        config_overlay={
            "harness": "codex",
            "llm_model": "gpt-6-astra",
            "reasoning_effort": "ultra",
        },
    )
    assert len(runner.calls_of("harness_probe")) == 1
    _checkpoint(db_conn, source)
    child = meiva.agents.spawn(fork_from=source, machine="local-test")
    assert _harness(db_conn, child) == "codex"
    with pytest.raises(ForkHarnessMismatch, match="onto harness 'meiva'"):
        meiva.agents.spawn(
            fork_from=source, machine="local-test", config_overlay={"harness": "meiva"}
        )
    assert _harness(db_conn, source) == "codex"
    stored = db_conn.execute(
        "SELECT config_overlay FROM agents_meta WHERE id=%s", (source,)
    ).fetchone()
    assert stored is not None
    assert stored[0]["llm_model"] == "gpt-6-astra"
    assert stored[0]["reasoning_effort"] == "ultra"
    assert len(wire.requests) == 3


@pytest.mark.parametrize(
    ("harness", "model", "effort", "legacy"),
    [
        ("codex", "gpt-6-astra", "ultra", False),
        ("claude_code", "claude-sonnet-5-5", "high", False),
        ("codex", "gpt-6-astra", "ultra", True),
    ],
)
def test_keyed_sdk_external_fork_pins_registry_source(
    wire: AppTransport,
    runner: RunnerOps,
    db_conn: psycopg.Connection,
    harness: str,
    model: str,
    effort: str,
    legacy: bool,
) -> None:
    source = sdk(
        config={"harness": harness, "llm_model": model, "reasoning_effort": effort},
        idempotency_key="provider-parent",
    )
    if legacy:
        ancestor = sdk(
            config={"harness": harness, "llm_model": model, "reasoning_effort": effort},
            idempotency_key="provider-grandparent",
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET fork_source_agent_id=%s, fork_source_checkpoint_id='historic' "
            "WHERE id=%s",
            (ancestor, source),
        )
        _checkpoint(db_conn, source)

    child = sdk(fork_from=source, config=None, idempotency_key="provider-fork")
    assert sdk(fork_from=source, config=None, idempotency_key="provider-fork") == child
    rows = db_conn.execute(
        "SELECT id, fork_source_checkpoint_id, fork_source_kind, fork_source_harness, "
        "fork_source_machine, fork_source_locator, fork_clone_op_id "
        "FROM agents_meta WHERE fork_source_agent_id = %s",
        (source,),
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][:-1] == (
        child,
        None,
        "external",
        harness,
        "local-test",
        "source-provider-session",
    )
    assert rows[0][-1] is not None
    assert db_conn.execute(
        "SELECT kind, source FROM inbound_messages WHERE agent_id = %s ORDER BY id", (child,)
    ).fetchall() == [("fork", f"agent:{source}"), ("chat", "user")]
    assert (
        db_conn.execute("SELECT 1 FROM checkpoints WHERE thread_id=%s", (str(child),)).fetchone()
        is None
    )
    assert runner.payloads("harness_fork_locator") == [{"agent_id": source, "harness": harness}]
    assert len(wire.distinct()) == (3 if legacy else 2)


def test_sdk_rejects_antigravity_before_birth(
    db_conn: psycopg.Connection,
    wire: AppTransport,
    runner: RunnerOps,
) -> None:
    source = sdk(idempotency_key="agy-parent")
    _ = db_conn.execute("UPDATE agents_meta SET harness='antigravity' WHERE id=%s", (source,))
    db_conn.commit()
    with pytest.raises(ForkHarnessMismatch, match="no supported fork entry"):
        sdk(fork_from=source, config=None, idempotency_key="agy-fork")
    assert db_conn.execute("SELECT count(*) FROM agents").fetchone() == (1,)
    assert runner.payloads("harness_fork_locator") == []
    assert len(wire.distinct()) == 2
