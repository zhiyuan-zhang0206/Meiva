import asyncio
import inspect
import secrets
from dataclasses import replace
from pathlib import Path

import psycopg
from psycopg_pool import AsyncConnectionPool

from base.api_contracts.agent_contract import Harness
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config import ConfigBoot
from base.config.service_read import ConfigAuthority
from base.config.tests.config_authority import config_authority as config_authority
from base.db.code_version_gate import ProcessDbGate
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.harness import HarnessBridge
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.registration import SecureRandom
from base.packages.tests.model_catalog import model_catalog as model_catalog
from ops.agents.tests.test_agents_internals import spawn_agent
from services.agent_runner.agent_host.lifecycle.configuration import host_policy
from services.agent_runner.agent_host.runtime import HarnessOomPolicy, HostCachePolicy
from services.agent_runner.agent_host.scheduling.wake_screening import read_stored_config
from services.agent_runner.agent_host.tests.host_policy import configured_policy
from services.agent_runner.agent_host.tests.runtime.host_support import Build, Row

# meiva:note
# Three chat models of the real catalog, standing for three different cluster defaults.
ALPHA = "claude-haiku-5-5"
BETA = "claude-sonnet-5-5"
TURN_TIMEOUT_S = 10


async def test_host_capacity_is_independent_and_fixed_at_construction(wired: Build) -> None:
    policy = configured_policy(max_concurrent_turns=1, default_model=ALPHA)
    first, _, _ = wired({}, policy=policy)
    second, _, _ = wired({}, policy=replace(policy, max_concurrent_turns=2))
    entered = asyncio.Event()

    async def queued() -> None:
        async with first.admission.admit(2):
            entered.set()

    async with first.admission.admit(1):
        task = asyncio.create_task(queued())
        await asyncio.sleep(0)
        assert first.admission.waiting == 1
        async with second.admission.admit(1), second.admission.admit(2):
            assert second.admission.waiting == 0
            assert not entered.is_set()
    await task
    assert entered.is_set()
    assert first.admission.limit == 1
    assert second.admission.limit == 2


async def test_each_host_runs_its_own_model_default_and_an_explicit_pin_outranks_it(
    wired: Build,
) -> None:
    first_policy = configured_policy(max_concurrent_turns=0, default_model=ALPHA)
    second_policy = replace(first_policy, default_model=BETA)
    first, first_graph, _ = wired({1: Row(pending_chat="Start work")}, policy=first_policy)
    second, second_graph, _ = wired({2: Row(pending_chat="Start work")}, policy=second_policy)
    await asyncio.wait_for(asyncio.gather(first.run_turn(1), second.run_turn(2)), TURN_TIMEOUT_S)
    assert first_graph.observations[-1].model == ALPHA
    assert first_graph.observations[-1].served_model == ALPHA
    assert second_graph.observations[-1].model == BETA

    pinned, graph, _ = wired(
        {3: Row(pending_chat="Start work", overlay={"llm_model": ALPHA})}, policy=second_policy
    )
    await asyncio.wait_for(pinned.run_turn(3), TURN_TIMEOUT_S)
    assert graph.observations[-1].model == ALPHA, "an explicit pin outranks the host's default"
    await asyncio.gather(first.aclose(), second.aclose(), pinned.aclose())


async def test_each_host_keeps_runtimes_by_its_own_cache_bounds(wired: Build) -> None:
    first_policy = configured_policy(
        max_concurrent_turns=0,
        cache=HostCachePolicy(
            idle_ttl_seconds=60.0, external_harness_idle_ttl_seconds=60.0, size=4
        ),
    )
    second_policy = replace(
        first_policy,
        cache=HostCachePolicy(
            idle_ttl_seconds=60.0, external_harness_idle_ttl_seconds=60.0, size=1
        ),
    )
    first, _, _ = wired(
        {agent_id: Row(pending_chat="Start work") for agent_id in (1, 2, 3)},
        policy=first_policy,
    )
    second, _, _ = wired(
        {agent_id: Row(pending_chat="Start work") for agent_id in (4, 5, 6)},
        policy=second_policy,
    )
    for agent_id in (1, 2, 3):
        await asyncio.wait_for(first.run_turn(agent_id), TURN_TIMEOUT_S)
    for agent_id in (4, 5, 6):
        await asyncio.wait_for(second.run_turn(agent_id), TURN_TIMEOUT_S)

    assert list(first._runtimes) == [1, 2, 3]
    assert list(second._runtimes) == [6], "the least recently used are evicted down to the bound"
    await asyncio.gather(first.aclose(), second.aclose())


def test_harness_oom_policy_tiers_visible_and_hidden_agents() -> None:
    policy = HarnessOomPolicy(visible_score_adj=500, hidden_score_adj=800)
    assert policy.score_for(display_to_user=True) == 500
    assert policy.score_for(display_to_user=False) == 800


def test_host_policy_reads_harness_oom_scores_from_config(tmp_path: Path) -> None:
    config = ConfigBoot(
        environment={
            "MEIVA_HOME": str(tmp_path),
            "MEIVA_GATEWAY_ENABLED": "true",
            "MEIVA_HARNESS_OOM_SCORE_ADJ": "450",
            "MEIVA_HARNESS_HIDDEN_OOM_SCORE_ADJ": "850",
        }
    )
    config.boot()
    _ = config.ensure_eager()

    policy = host_policy(
        config,
        keys=ProviderKeys({}),
        rng=SecureRandom(secrets.SystemRandom()),
        pid=12345,
        user_home=tmp_path,
        python=tmp_path / "python",
    )

    assert policy.harness_oom == HarnessOomPolicy(visible_score_adj=450, hidden_score_adj=850)


async def test_read_stored_config_reads_display_to_user(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    config_authority: ConfigAuthority,
    model_catalog: ModelCatalog,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> None:
    del redis_url
    visible_id = spawn_agent(
        harness="codex",
        config={"llm_model": "gpt-6.1-sol", "reasoning_effort": "high"},
        config_authority=config_authority,
        model_catalog=model_catalog,
        database_gate=database_gate,
        local_machine=machine_identity,
    )
    hidden_id = spawn_agent(
        harness="codex",
        config={"llm_model": "gpt-6.1-sol", "reasoning_effort": "high"},
        config_authority=config_authority,
        model_catalog=model_catalog,
        database_gate=database_gate,
        local_machine=machine_identity,
    )
    visible_before = await read_stored_config(aops_pool, visible_id)
    assert visible_before is not None and visible_before.display_to_user is True

    _ = db_conn.execute(
        "ALTER TABLE agents_meta ADD COLUMN IF NOT EXISTS display_to_user BOOLEAN NOT NULL DEFAULT TRUE"
    )
    _ = db_conn.execute(
        "UPDATE agents_meta SET display_to_user = FALSE WHERE id = %s", (hidden_id,)
    )
    db_conn.commit()

    visible = await read_stored_config(aops_pool, visible_id)
    hidden = await read_stored_config(aops_pool, hidden_id)
    assert visible is not None and visible.display_to_user is True
    assert hidden is not None and hidden.display_to_user is False


async def test_agent_host_passes_tiered_oom_score_adj_for_visible_and_hidden_agents(
    wired: Build,
    db_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_codex = fake_bin / "codex"
    _ = fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_codex.chmod(0o755)
    policy = configured_policy(
        harness_oom=HarnessOomPolicy(visible_score_adj=500, hidden_score_adj=800),
        harness_environ={"PATH": str(fake_bin), "HOME": str(tmp_path)},
    )
    host, _, _ = wired(
        {
            101: Row(harness="codex"),
            102: Row(harness="codex"),
        },
        policy=policy,
    )
    _ = db_conn.execute(
        "ALTER TABLE agents_meta ADD COLUMN IF NOT EXISTS display_to_user BOOLEAN NOT NULL DEFAULT TRUE"
    )
    _ = db_conn.execute("UPDATE agents_meta SET display_to_user = FALSE WHERE id = 102")
    db_conn.commit()

    observed: dict[int, int | None] = {}
    try:
        for agent_id in (101, 102):
            stored = await read_stored_config(host._control_pool, agent_id)
            assert stored is not None
            slices = policy.resolve_slices({}, {}, {})
            runtime = await host._build_runtime(
                agent_id,
                stored.fingerprint,
                slices,
                incarnation=None,
                harness=Harness.CODEX,
                birth_config=stored.birth_config,
                oom_score_adj=policy.harness_oom.score_for(display_to_user=stored.display_to_user),
            )
            assert isinstance(runtime.harness_bridge, HarnessBridge)
            created = runtime.harness_bridge._factory("test-handle")
            session = await created if inspect.isawaitable(created) else created
            assert isinstance(session, CodexSession)
            observed[agent_id] = session.config.oom_score_adj
        assert observed == {101: 500, 102: 800}
    finally:
        await host.aclose()
