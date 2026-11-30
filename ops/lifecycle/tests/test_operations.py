# pyright: reportUnknownArgumentType=warning, reportUnknownLambdaType=warning
# meiva:note
# The `ops` op clusters: ops-server-callable RPC implementations.
#
# Free functions backing both the gateway FastAPI handlers and the in-process dispatch in
# services/agent_runner/agent_ops/daemon.py. These tests pin the contract independently of either
# entry point: dispatch routing in the ops server has its own coverage in
# services/agent_runner/agent_ops/tests/test_daemon.py, endpoint smoke tests live in
# gateway/tests/routers/cluster_endpoints/test_cluster_routes.py.

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg_pool import ConnectionPool
from pydantic import ValidationError

from base.api_contracts.agent_contract import InvalidModelConfig
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.events.live.bus import EventBus
from base.host.proc import run_bounded
from base.host.tests.short_tmp import short_tmp as short_tmp
from base.lm.catalog import ModelCatalog
from base.packages.plugins.config_registration import validate_config_overlay_shape
from base.packages.plugins.plugin_errors import InvalidConfigOverlay
from base.packages.tests.model_catalog import inert_keys
from base.paths import resolve_meiva_home
from ops import lifecycle
from ops.lifecycle import launch
from ops.lifecycle.tests.loopback.agent_host import ServedAgentHost
from ops.rpc_schemas import (
    RestartAgentRequest,
    SpawnAgentRequest,
)


class TestSpawnAgentRequestSourceValidation:
    """F1: an illegal prompt_source must be rejected at the schema boundary,
    not silently accepted and deferred to the agent claim node — where an
    unrecognized envelope source raises ValueError and kills the just-spawned
    process. The schema reuses base.agents.messages.envelope.validate_source so the legal set
    stays single-sourced with the claim-side wrap."""

    def test_rejects_unrecognized_source(self) -> None:
        # The old `ui:` channel prefix is gone — it must now fail the boundary.
        with pytest.raises(ValidationError):
            SpawnAgentRequest(prompt="hi", prompt_source="ui:web")

    def test_accepts_user_source(self) -> None:
        body = SpawnAgentRequest(
            prompt="hi",
            prompt_source="user",
            config={"llm_model": "deepseek-flash", "reasoning_effort": "max"},
        )
        assert body.prompt_source == "user"

    def test_accepts_agent_source(self) -> None:
        body = SpawnAgentRequest(
            prompt="hi",
            prompt_source="agent:3",
            config={"llm_model": "deepseek-flash", "reasoning_effort": "max"},
        )
        assert body.prompt_source == "agent:3"

    def test_no_source_validation_without_prompt(self) -> None:
        # prompt_source is only meaningful alongside a prompt; a spawn without a
        # prompt (fork / blank agent) carries no source to validate.
        body = SpawnAgentRequest(
            spawner="user", config={"llm_model": "deepseek-flash", "reasoning_effort": "max"}
        )
        assert body.prompt_source is None


# meiva:note
# Restart overlays are checked by the operation, which holds the home their plugin config
# classes come from, in the gateway and runner process profiles alike.
class TestRestartAgentRequestConfigOverlay:
    @pytest.mark.parametrize("profile", ["gateway", "runner"])
    def test_validates_overlay_in_boundary_profile(self, profile: str, tmp_path: Path) -> None:
        child = Path(__file__).with_name("_restart_profile_child.py")
        result = run_bounded(
            [sys.executable, str(child), profile],
            timeout=20,
            capture_output=True,
            text=True,
            env={
                "MEIVA_HOME": str(tmp_path),
                "MEIVA_CONFIG_FETCH": "skip",
                "MEIVA_PROCESS_PROFILE": profile,
                "MEIVA_CONFIG_BOOT": "eager",
            },
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == profile

    @pytest.mark.parametrize(
        "config_overlay",
        [
            {"definitely_not_a_config_field": "x"},
            {"exec_timeout_seconds": "not-a-number"},
            {"reasoning_effort": "turbo"},
        ],
    )
    def test_rejects_invalid_overlay(
        self, config_overlay: dict[str, object], unit_home: Path
    ) -> None:
        with pytest.raises(InvalidConfigOverlay):
            validate_config_overlay_shape(config_overlay, home=unit_home)

    @pytest.mark.parametrize("config_overlay", [None, {}])
    def test_accepts_legacy_empty_overlay_forms(
        self, config_overlay: dict[str, object] | None
    ) -> None:
        body = RestartAgentRequest(message="restarting", config_overlay=config_overlay)
        assert body.config_overlay == config_overlay

    def test_normalizes_and_validates_message(self) -> None:
        body = RestartAgentRequest(message="  Zhiyuan reloading agent config  ")
        assert body.message == "Zhiyuan reloading agent config"
        for invalid in ("", "   ", "x" * 1_000_001):
            with pytest.raises(ValidationError):
                RestartAgentRequest(message=invalid)


@pytest.mark.asyncio
async def test_restart_agent_op_persists_message_on_restart_inbound(
    lifecycle_agent_id: int,
    database: Database,
    event_bus: EventBus,
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    model_catalog: ModelCatalog,
) -> None:
    result = await lifecycle.lifecycle_op(
        database,
        event_bus,
        f"/api/agents/{lifecycle_agent_id}/restart",
        {"source": "user", "message": "Zhiyuan switching model"},
        db_pool,
        catalog=model_catalog,
        agent_host_port=8114,
        home=resolve_meiva_home(),
    )
    assert result.status == "enqueued"
    assert db_conn.execute(
        "SELECT kind, source, content, status FROM inbound_messages WHERE agent_id=%s",
        (lifecycle_agent_id,),
    ).fetchall() == [("restart", "user", "Zhiyuan switching model", "pending")]


class TestSpawnPrechecksBlocking:
    def test_fork_resolves_checkpoint(
        self,
        db_conn: psycopg.Connection,
        db_pool: ConnectionPool,
        lifecycle_agent_id: int,
        config_authority: ConfigAuthority,
        model_catalog: ModelCatalog,
    ) -> None:
        db_conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint, metadata) "
            "VALUES (%s, 'ckpt:v1', '{}'::jsonb, '{}'::jsonb)",
            (str(lifecycle_agent_id),),
        )
        db_conn.commit()
        checkpoint = launch.spawn_prechecks_blocking(
            SpawnAgentRequest(spawner="user", fork_from=lifecycle_agent_id),
            db_pool,
            catalog=model_catalog,
            keys=inert_keys(model_catalog),
            authority=config_authority,
        )
        assert checkpoint == "ckpt:v1"

    def test_fork_empty_raises(
        self,
        db_pool: ConnectionPool,
        lifecycle_agent_id: int,
        config_authority: ConfigAuthority,
        model_catalog: ModelCatalog,
    ) -> None:
        from base.api_contracts.agent_contract import ForkSourceEmpty

        with pytest.raises(ForkSourceEmpty):
            launch.spawn_prechecks_blocking(
                SpawnAgentRequest(spawner="user", fork_from=lifecycle_agent_id),
                db_pool,
                catalog=model_catalog,
                keys=inert_keys(model_catalog),
                authority=config_authority,
            )

    def test_plain_spawn_needs_no_checkpoint(
        self,
        db_pool: ConnectionPool,
        config_authority: ConfigAuthority,
        model_catalog: ModelCatalog,
    ) -> None:
        checkpoint = launch.spawn_prechecks_blocking(
            SpawnAgentRequest(
                spawner="user", config={"llm_model": "deepseek-flash", "reasoning_effort": "max"}
            ),
            db_pool,
            catalog=model_catalog,
            keys=inert_keys(model_catalog),
            authority=config_authority,
        )
        assert checkpoint is None


# meiva:note
# The runner validates forwarded restart bodies before any DB write.
@pytest.mark.asyncio
async def test_restart_lifecycle_op_validates_overlay_on_the_runner(
    lifecycle_agent_id: int,
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    database: Database,
    event_bus: EventBus,
    model_catalog: ModelCatalog,
) -> None:
    with pytest.raises(InvalidModelConfig):
        await lifecycle.lifecycle_op(
            database,
            event_bus,
            f"/api/agents/{lifecycle_agent_id}/restart",
            {"message": "restarting", "config_overlay": {"definitely_not_a_config_field": "x"}},
            db_pool,
            catalog=model_catalog,
            agent_host_port=8114,
            home=resolve_meiva_home(),
        )
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (lifecycle_agent_id,)
    ).fetchone() == (0,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/agents/bogus",
        "/api/agents/999/terminate",
        "/api/agents/999/kill",
        "/api/agents/999/resurrect-explicit",
        "/api/agents/999/resurrect-if-pending-work",
    ],
)
async def test_lifecycle_op_unparseable_path_raises(
    path: str,
    database: Database,
    event_bus: EventBus,
    db_pool: ConnectionPool,
    model_catalog: ModelCatalog,
) -> None:
    with pytest.raises(ValueError, match="lifecycle path not recognized"):
        await lifecycle.lifecycle_op(
            database,
            event_bus,
            path,
            {},
            db_pool,
            catalog=model_catalog,
            agent_host_port=8114,
            home=resolve_meiva_home(),
        )


@pytest.mark.asyncio
async def test_scheduled_native_restart_losing_claim_race_preserves_running_turn(
    lifecycle_agent_id: int,
    database: Database,
    event_bus: EventBus,
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    model_catalog: ModelCatalog,
    agent_host: ServedAgentHost,
) -> None:
    from base.sessions.tests.poll_until import poll_until_async

    db_conn.execute("UPDATE agents_meta SET status='idling' WHERE id=%s", (lifecycle_agent_id,))
    db_conn.commit()
    # meiva:note
    # The uncommitted claim wins the lock while the restart reads its old idling snapshot.
    db_conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (lifecycle_agent_id,))
    attempt = asyncio.create_task(
        lifecycle.restart_agent_op(
            database,
            event_bus,
            lifecycle_agent_id,
            RestartAgentRequest(source="user", message="scheduled race"),
            db_pool,
            catalog=model_catalog,
            default_model="deepseek-flash",
            home=agent_host.host.home,
            require_quiescent=True,
        )
    )

    def waiting_for_claim_lock() -> bool:
        db_conn.execute("SELECT pg_stat_clear_snapshot()")
        row = db_conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname=current_database() "
            "AND wait_event_type='Lock' AND query LIKE 'SELECT status, harness%FOR UPDATE%')"
        ).fetchone()
        assert row is not None
        return bool(row[0])

    try:
        await poll_until_async(waiting_for_claim_lock, timeout=5, what="scheduled restart row lock")
    finally:
        db_conn.commit()
    with pytest.raises(ValueError, match=r"must be idling"):
        await attempt
    assert agent_host.served.posted == []
    assert db_conn.execute(
        "SELECT status FROM agents_meta WHERE id=%s", (lifecycle_agent_id,)
    ).fetchone() == ("running",)
    assert (
        db_conn.execute(
            "SELECT kind FROM inbound_messages WHERE agent_id=%s AND kind IN ('restart','terminate')",
            (lifecycle_agent_id,),
        ).fetchall()
        == []
    )
