from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.preparation.external import (
    LegacyPreparationSeed,
    TurnFacts,
    confirm_external,
    import_legacy_preparation,
    prepare_external,
)
from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import Harness
from base.api_contracts.preparation import HookCallPlan, HookPayload, HookState, HookUpdate
from base.config.tests.configuration import defaults
from base.db import create_agent
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import EXTERNAL_PREPARATION_MARKER
from base.host.env.agent_slices import AgentSlices
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from base.packages.plugins.extensions import ExtensionRegistry
from base.packages.plugins.loading import FaceMode
from base.packages.plugins.loading.faces import import_faces
from base.paths import harness_sessions_dir, workspace_dir

_MACHINE = "external-preparation-test"


def _setup(
    conn: psycopg.Connection, pool: AsyncConnectionPool, home: Path
) -> tuple[int, MeivaContext]:
    agent_id = create_agent(conn)
    owner = RuntimeIncarnation(agent_id, uuid4(), uuid4())
    _ = conn.execute(
        "INSERT INTO agents_meta (id, status, machine, harness, runtime_generation, runtime_owner) "
        "VALUES (%s, 'running', %s, 'codex', %s, %s) ON CONFLICT (id) DO UPDATE SET "
        "status = EXCLUDED.status, machine = EXCLUDED.machine, harness = EXCLUDED.harness, "
        "runtime_generation = EXCLUDED.runtime_generation, runtime_owner = EXCLUDED.runtime_owner",
        (agent_id, _MACHINE, owner.generation, owner.owner),
    )
    conn.commit()
    workspace_dir(agent_id, home=home).mkdir(parents=True, exist_ok=True)
    registry = import_faces(home=home, mode=FaceMode.EXTERNAL).registry
    return agent_id, MeivaContext(
        agent=AgentSlices.resolve(
            {"passive_memory_recall_enabled": True, "to_user_soft_limit_words": 1},
            default_reader=defaults(),
        ),
        extensions=registry,
        harness=Harness.CODEX,
        meiva_home=home,
        ops_pool=pool,
        original_incarnation=owner,
    )


async def test_prepared_hook_replays_and_commits_across_turns(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    workspace = workspace_dir(agent_id, home=unit_home)
    panel = workspace / "to_user.md"
    _ = panel.write_text("one two three")
    calls: list[HookCallPlan] = []

    async def rank(plan: HookCallPlan) -> HookPayload:
        calls.append(plan)
        return {
            "hits": [{"path": "one.md", "description": "found", "score": 0.99, "chunk": ""}],
            "present": ["one.md"],
        }

    async def prepare(key: str, *, compacted: bool = False) -> str | None:
        return await prepare_external(
            ctx,
            agent_id,
            attempt_id=key,
            turn=TurnFacts(newest_text=("test turn",), recallable=True, compacted=compacted),
            dispatch=rank,
        )

    first = await prepare("a")
    assert first is not None
    assert "one.md" in first and "soft limit is 1" in first
    assert await prepare("a") == first
    assert len(calls) == 1
    await confirm_external(ctx, agent_id, attempt_id="a")
    await confirm_external(ctx, agent_id, attempt_id="a")

    assert await prepare("b") is None
    assert len(calls) == 2 and calls[-1].inputs["exclude"] == ("one.md",)
    await confirm_external(ctx, agent_id, attempt_id="b")
    _ = panel.write_text("one two three four")
    compact = await prepare("c", compacted=True)
    assert compact is not None and "one.md" in compact and "soft limit is 1" in compact
    assert len(calls) == 3 and calls[-1].inputs["exclude"] == ()


async def test_unknown_dispatch_falls_back_once_and_old_owner_cannot_confirm(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    attempted: list[str] = []

    async def lose_result(plan: HookCallPlan) -> HookPayload:
        attempted.append(plan.intent.key.provider_key())
        raise RuntimeError("provider result lost")

    async def prepare() -> str | None:
        return await prepare_external(
            ctx,
            agent_id,
            attempt_id="same",
            turn=TurnFacts(newest_text=("test turn",), recallable=True, compacted=False),
            dispatch=lose_result,
        )

    with pytest.raises(RuntimeError, match="provider result lost"):
        _ = await prepare()
    assert await prepare() is None
    assert len(attempted) == 1
    row = db_conn.execute(
        "SELECT document #>> '{planned,0,calls,0,phase}', "
        "document #>> '{planned,0,calls,0,usage_unknown}' FROM runtime_external_preparation "
        "WHERE agent_id = %s AND record_key = 'attempt:same'",
        (agent_id,),
    ).fetchone()
    assert row == ("fallback", "true")

    original = ctx.original_incarnation
    assert original is not None
    new = replace(original, generation=uuid4())
    _ = db_conn.execute(
        "UPDATE agents_meta SET runtime_generation = %s WHERE id = %s",
        (new.generation, agent_id),
    )
    db_conn.commit()
    with pytest.raises(StaleIncarnationError):
        await confirm_external(ctx, agent_id, attempt_id="same")
    await confirm_external(replace(ctx, original_incarnation=new), agent_id, attempt_id="same")


async def test_old_schema_preserves_preparation_in_local_journal(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    _ = db_conn.execute("ALTER TABLE runtime_external_preparation RENAME TO pending_preparation")
    _ = db_conn.execute(
        "DELETE FROM schema_migrations WHERE name = %s", (EXTERNAL_PREPARATION_MARKER,)
    )
    db_conn.commit()
    try:
        await _old_schema_turn(ctx, agent_id)
    finally:
        _ = db_conn.execute(
            "ALTER TABLE pending_preparation RENAME TO runtime_external_preparation"
        )
        _ = db_conn.execute(
            "INSERT INTO schema_migrations (name) VALUES (%s)", (EXTERNAL_PREPARATION_MARKER,)
        )
        db_conn.commit()
    await confirm_external(ctx, agent_id, attempt_id="old")


async def _old_schema_turn(ctx: MeivaContext, agent_id: int) -> None:
    calls: list[HookCallPlan] = []

    async def rank(plan: HookCallPlan) -> HookPayload:
        calls.append(plan)
        return {}

    for _ in range(2):
        assert (
            await prepare_external(
                ctx,
                agent_id,
                attempt_id="old",
                turn=TurnFacts(newest_text=("test turn",), recallable=True, compacted=False),
                dispatch=rank,
            )
            is None
        )
    assert len(calls) == 1


async def test_import_frozen_preparation_before_external_activation(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    seed = LegacyPreparationSeed.model_validate(
        {
            "agent_id": agent_id,
            "epoch": 0,
            "checkpoint_id": "frozen-source-checkpoint",
            "compact_version": 2,
            "memory": {"window": 2, "injected_paths": ["prior.md"]},
            "panel": {"panel_written": True, "last_seen_compact": 2, "reminded": ["over_limit"]},
            "skills": {"window": 2, "read": ["read"], "prompted": ["offered"]},
        }
    )
    journal = harness_sessions_dir(home=unit_home) / "preparation-v1"
    async with async_write_transaction(aops_pool) as conn:
        with pytest.raises(ValueError, match="terminated agent"):
            _ = await import_legacy_preparation(conn, seed, journal_root=journal)
    _ = db_conn.execute(
        "UPDATE agents_meta SET status = 'terminated' WHERE id = %s",
        (agent_id,),
    )
    db_conn.commit()
    async with async_write_transaction(aops_pool) as conn:
        assert await import_legacy_preparation(conn, seed, journal_root=journal)
        assert not await import_legacy_preparation(conn, seed, journal_root=journal)

    _ = db_conn.execute(
        "UPDATE agents_meta SET status = 'running' WHERE id = %s",
        (agent_id,),
    )
    db_conn.commit()
    _ = (workspace_dir(agent_id, home=unit_home) / "to_user.md").write_text("still too many words")
    calls: list[HookCallPlan] = []

    async def rank(plan: HookCallPlan) -> HookPayload:
        calls.append(plan)
        return {}

    assert (
        await prepare_external(
            ctx,
            agent_id,
            attempt_id="after-import",
            turn=TurnFacts(newest_text=("next",), recallable=True, compacted=False),
            dispatch=rank,
        )
        is None
    )
    assert len(calls) == 1 and calls[0].inputs["exclude"] == ("prior.md",)
    await confirm_external(ctx, agent_id, attempt_id="after-import")
    row = db_conn.execute(
        "SELECT document->>'imported_from', document #> '{hooks,2,payload,read}' "
        "FROM runtime_external_preparation WHERE agent_id = %s AND record_key = 'state'",
        (agent_id,),
    ).fetchone()
    assert row == ("frozen-source-checkpoint", ["read"])


async def test_result_survives_failure_before_prepared_note_commits(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    registry = ctx.extensions
    assert registry is not None

    def lose_prepared(
        _state: HookState, _version: int, _plans: tuple[HookCallPlan, ...], _facts: HookPayload
    ) -> HookUpdate:
        raise RuntimeError("prepared note was not committed")

    failing = ExtensionRegistry(
        tuple(
            (
                plugin,
                replace(
                    contributions,
                    preparation=tuple(
                        replace(hook, settle=lose_prepared) if plugin == "meiva_memory" else hook
                        for hook in contributions.preparation
                    ),
                ),
            )
            for plugin, contributions in registry.plugins
        )
    )
    calls: list[HookCallPlan] = []

    async def rank(plan: HookCallPlan) -> HookPayload:
        calls.append(plan)
        return {
            "hits": [{"path": "durable.md", "description": "found", "score": 0.99, "chunk": ""}],
            "present": ["durable.md"],
        }

    async def prepare(boot: MeivaContext) -> str | None:
        return await prepare_external(
            boot,
            agent_id,
            attempt_id="result-replay",
            turn=TurnFacts(newest_text=("next",), recallable=True, compacted=False),
            dispatch=rank,
        )

    with pytest.raises(RuntimeError, match="prepared note was not committed"):
        _ = await prepare(replace(ctx, extensions=failing))
    note = await prepare(ctx)
    assert note is not None and "durable.md" in note
    assert len(calls) == 1
