from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

import meiva.agents
from base.api_contracts.agent_contract import (
    ForkHarnessMismatch,
    ForkSourceEmpty,
    Harness,
    HarnessBilling,
)
from base.cluster.machine import MachineIdentityReader
from base.deploy.schema.forward_markers import EXTERNAL_FORK_BIRTH
from base.packages.tests.model_catalog import model_catalog as model_catalog
from gateway.schemas.models import HarnessAvailability, HarnessModelOption
from gateway.tests.auth.gateway_config import gateway_test_client, spawn_via_http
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


@contextmanager
def _checkpoint_tables_unavailable(conn: psycopg.Connection) -> Generator[None]:
    tables = ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations")
    rename = sql.SQL("ALTER TABLE {} RENAME TO {}")
    with conn.transaction():
        for table in tables:
            _ = conn.execute(
                rename.format(sql.Identifier(table), sql.Identifier(f"guarded_{table}"))
            )
    try:
        yield
    finally:
        with conn.transaction():
            for table in tables:
                _ = conn.execute(
                    rename.format(sql.Identifier(f"guarded_{table}"), sql.Identifier(table))
                )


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

    with _checkpoint_tables_unavailable(db_conn):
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
    with (
        _checkpoint_tables_unavailable(db_conn),
        pytest.raises(ForkHarnessMismatch, match="no supported fork entry"),
    ):
        _ = sdk(fork_from=source, config=None, idempotency_key="agy-fork")
    assert db_conn.execute("SELECT count(*) FROM agents").fetchone() == (1,)
    assert runner.payloads("harness_fork_locator") == []
    assert len(wire.distinct()) == 2


def test_sdk_external_fork_waits_for_provider_birth_schema(
    db_conn: psycopg.Connection,
    wire: AppTransport,
    runner: RunnerOps,
) -> None:
    source = sdk(
        config={"harness": "codex", "llm_model": "gpt-6-astra", "reasoning_effort": "ultra"},
        idempotency_key="before-provider-schema",
    )
    _checkpoint(db_conn, source)
    with db_conn.transaction():
        marker = db_conn.execute(
            "DELETE FROM schema_migrations WHERE name=%s RETURNING applied_at",
            (EXTERNAL_FORK_BIRTH,),
        ).fetchone()
        assert marker is not None
    try:
        with (
            _checkpoint_tables_unavailable(db_conn),
            pytest.raises(ForkSourceEmpty, match="external fork birth requires"),
        ):
            _ = sdk(fork_from=source, config=None, idempotency_key="deferred-fork")
    finally:
        with db_conn.transaction():
            _ = db_conn.execute(
                "INSERT INTO schema_migrations (name, applied_at) VALUES (%s, %s)",
                (EXTERNAL_FORK_BIRTH, marker[0]),
            )
    with db_conn.transaction():
        assert db_conn.execute("SELECT count(*) FROM agents").fetchone() == (1,)
    assert runner.payloads("harness_fork_locator") == []
    assert len(wire.distinct()) == 2
    with _checkpoint_tables_unavailable(db_conn):
        child = sdk(fork_from=source, config=None, idempotency_key="deferred-fork")
    assert _harness(db_conn, child) == Harness.CODEX.value
    assert runner.payloads("harness_fork_locator") == [
        {"agent_id": source, "harness": Harness.CODEX.value}
    ]


@pytest.mark.parametrize(
    ("harness", "model", "effort"),
    [
        (Harness.ANTIGRAVITY, "gemini-4-argon", "high"),
        (Harness.CLAUDE_CODE, "claude-sonnet-5-5", "high"),
        (Harness.CODEX, "gpt-6-astra", "ultra"),
    ],
)
def test_external_gateway_lifecycle_runs_without_checkpoint_storage(
    db_conn: psycopg.Connection,
    gateway_local_runner: RunnerOps,
    machine_identity: MachineIdentityReader,
    harness: Harness,
    model: str,
    effort: str,
) -> None:
    with (
        gateway_test_client(machine=machine_identity) as gateway,
        _checkpoint_tables_unavailable(db_conn),
    ):
        gateway.app.state.harness_cache.store(
            gateway_local_runner.name,
            [
                HarnessAvailability(
                    harness=harness,
                    status="available",
                    reason="signed in",
                    launchable=True,
                    billing=HarnessBilling.SUBSCRIPTION,
                    models=[
                        HarnessModelOption(
                            id=model,
                            reasoning_effort_options=[effort],
                            reasoning_effort_default=effort,
                        )
                    ],
                )
            ],
        )
        birth = spawn_via_http(
            gateway,
            {
                "machine": gateway_local_runner.name,
                "prompt": "initial submission",
                "prompt_source": "user",
                "config": {"harness": harness, "llm_model": model, "reasoning_effort": effort},
            },
        )
        assert birth.status_code == 201, birth.text
        agent_id = birth.json()["id"]
        base = f"/api/agents/{agent_id}"
        _set_status(db_conn, agent_id, "running")
        steer = gateway.post(
            f"{base}/messages", json={"content": "steer while running", "source": "user"}
        )
        assert steer.status_code == 201, steer.text
        assert steer.json()["status"] == "running"
        interrupt = gateway.post(
            f"{base}/interrupt", json={"message": "interrupt and continue", "source": "user"}
        )
        assert interrupt.status_code == 200, interrupt.text
        assert interrupt.json()["status"] == "interrupted"
        restart = gateway.post(
            f"{base}/restart",
            json={"message": "self restart", "source": f"agent:{agent_id}", "at_turn_end": True},
        )
        assert restart.status_code == 200, restart.text
        assert restart.json()["status"] == "enqueued"
        _set_status(db_conn, agent_id, "terminated")
        resurrect = gateway.post(f"{base}/resurrect", json={"prompt": "resume after termination"})
        assert resurrect.status_code == 200, resurrect.text
        assert resurrect.json()["status"] == "spawned"
    assert _harness(db_conn, agent_id) == harness.value
    messages = db_conn.execute(
        "SELECT kind, content FROM inbound_messages WHERE agent_id=%s "
        "AND kind IN ('chat', 'interrupt', 'restart') ORDER BY id",
        (agent_id,),
    ).fetchall()
    assert messages == [
        ("chat", "initial submission"),
        ("chat", "steer while running"),
        ("chat", "interrupt and continue"),
        ("interrupt", ""),
        ("restart", "self restart"),
        ("chat", "resume after termination"),
    ]
    assert len(gateway_local_runner.calls_of("spawn-launch")) == 1
    assert len(gateway_local_runner.calls_of("lifecycle")) == 2


def _set_status(conn: psycopg.Connection, agent_id: int, status: str) -> None:
    with conn.transaction():
        _ = conn.execute("UPDATE agents_meta SET status=%s WHERE id=%s", (status, agent_id))
