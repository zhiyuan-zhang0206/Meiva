from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.preparation.external import (
    ExternalPreparationImportRequiredError,
    LegacyPreparationSeed,
    TurnFacts,
    activate_external_preparation,
    confirm_external,
    import_legacy_preparation,
    preparation_transaction,
    prepare_external,
    record_external_assistant_reply,
    sample_preparation_journal,
)
from base.agents.context import MeivaContext
from base.agents.epochs.model import RecordExtent
from base.agents.epochs.write import SwitchFacts, harness_switch
from base.agents.model.birth_config import (
    EXTERNAL_PREPARATION_BIRTH_VERSION,
    EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.preparation import HookCallPlan, HookPayload
from base.config.tests.configuration import defaults, fixture_slices
from base.db.tests.identity_rows import create_agent
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import EXTERNAL_PREPARATION_MARKER
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.packages.plugins.loading import FaceMode
from base.packages.plugins.loading.faces import import_faces
from base.paths import external_preparation_journal_dir, harness_sessions_dir, workspace_dir

_MACHINE = "external-preparation-activation-test"


class LayoutRequest(pytest.FixtureRequest):
    param: bool


@pytest.fixture(params=[True, False], ids=["postgres", "local-journal"])
def expanded(request: LayoutRequest, db_conn: psycopg.Connection) -> Iterator[bool]:
    if request.param:
        yield True
        return
    with db_conn.transaction():
        row = db_conn.execute(
            "DELETE FROM schema_migrations WHERE name=%s RETURNING applied_at",
            (EXTERNAL_PREPARATION_MARKER,),
        ).fetchone()
        assert row is not None
    try:
        yield False
    finally:
        db_conn.rollback()
        with db_conn.transaction():
            _ = db_conn.execute(
                "INSERT INTO schema_migrations (name, applied_at) VALUES (%s, %s)",
                (EXTERNAL_PREPARATION_MARKER, row[0]),
            )


def _setup(
    conn: psycopg.Connection,
    pool: AsyncConnectionPool,
    home: Path,
    *,
    harness: Harness,
    birth_version: bool = True,
) -> tuple[int, MeivaContext]:
    agent_id = create_agent(conn)
    owner = RuntimeIncarnation(agent_id, uuid4(), uuid4())
    birth = (
        Jsonb({EXTERNAL_PREPARATION_BIRTH_VERSION_KEY: EXTERNAL_PREPARATION_BIRTH_VERSION})
        if birth_version
        else None
    )
    _ = conn.execute(
        "INSERT INTO agents_meta "
        "(id, status, machine, harness, runtime_generation, runtime_owner, birth_config) "
        "VALUES (%s, 'running', %s, %s, %s, %s, %s) ON CONFLICT (id) DO UPDATE SET "
        "status = EXCLUDED.status, machine = EXCLUDED.machine, harness = EXCLUDED.harness, "
        "runtime_generation = EXCLUDED.runtime_generation, runtime_owner = EXCLUDED.runtime_owner, "
        "birth_config = EXCLUDED.birth_config",
        (agent_id, _MACHINE, harness.value, owner.generation, owner.owner, birth),
    )
    conn.commit()
    workspace_dir(agent_id, home=home).mkdir(parents=True, exist_ok=True)
    registry = import_faces(home=home, mode=FaceMode.EXTERNAL).registry
    return agent_id, MeivaContext(
        agent=fixture_slices(
            {"passive_memory_recall_enabled": True, "to_user_soft_limit_words": 1},
            default_reader=defaults(),
        ),
        extensions=registry,
        harness=harness,
        meiva_home=home,
        ops_pool=pool,
        original_incarnation=owner,
    )


def _apply_switch(
    db_conn: psycopg.Connection,
    ctx: MeivaContext,
    agent_id: int,
    target: Harness,
    *,
    leaving: RecordExtent | None = None,
    arriving: RecordExtent | None = None,
) -> MeivaContext:
    for statement, parameters in harness_switch(
        agent_id,
        SwitchFacts(target.value, None, "user", None, leaving=leaving, arriving=arriving),
    ):
        _ = db_conn.execute(statement, parameters)
    db_conn.commit()
    return replace(ctx, harness=target)


async def _record_memory_turn(
    ctx: MeivaContext,
    agent_id: int,
    *,
    attempt_id: str,
    memory_path: str | None = None,
) -> tuple[str, ...]:
    excluded: list[tuple[str, ...]] = []

    async def rank(plan: HookCallPlan) -> HookPayload:
        raw = plan.inputs["exclude"]
        assert isinstance(raw, tuple)
        excluded.append(tuple(str(item) for item in raw))
        if memory_path is None:
            return {}
        return {
            "hits": [{"path": memory_path, "description": "found", "score": 0.99, "chunk": ""}],
            "present": [memory_path],
        }

    _ = await prepare_external(
        ctx,
        agent_id,
        attempt_id=attempt_id,
        turn=TurnFacts(newest_text=("switch turn",), recallable=True, compacted=False),
        dispatch=rank,
    )
    await confirm_external(ctx, agent_id, attempt_id=attempt_id)
    assert len(excluded) == 1
    return excluded[0]


@pytest.mark.usefixtures("expanded")
async def test_returning_to_backfilled_harness_after_activated_epoch_activates_cleanly(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ag_ctx = _setup(
        db_conn, aops_pool, unit_home, harness=Harness.ANTIGRAVITY, birth_version=False
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs"
        "(agent_id, seq, harness, session_id, switched_by, started_at, ended_at) "
        "VALUES (%s, 6, 'claude_code', NULL, 'backfill', "
        "now() - interval '15 days', now() - interval '14 days')",
        (agent_id,),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id, seq, harness, session_id, switched_by) "
        "VALUES (%s, 7, 'antigravity', '03167fad-ag', 'user')",
        (agent_id,),
    )
    db_conn.commit()
    seed = LegacyPreparationSeed.model_validate(
        {
            "agent_id": agent_id,
            "epoch": 7,
            "checkpoint_id": "epoch-7-frozen-checkpoint",
            "compact_version": 2,
            "memory": {"window": 2, "injected_paths": ["antigravity-only.md"]},
            "has_assistant_reply": True,
        }
    )
    _ = db_conn.execute("UPDATE agents_meta SET status='idling' WHERE id=%s", (agent_id,))
    db_conn.commit()
    journal = await sample_preparation_journal(
        external_preparation_journal_dir(home=unit_home), agent_id, seed.epoch
    )
    async with async_write_transaction(aops_pool) as conn:
        assert await import_legacy_preparation(conn, seed, journal=journal)
    _ = db_conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (agent_id,))
    db_conn.commit()
    FileSessionRegistry(harness_sessions_dir(home=unit_home)).save(
        SessionRecord(
            agent_id=agent_id,
            session_id="32718e04-cc",
            cwd=str(workspace_dir(agent_id, home=unit_home)),
            model="",
            created_at="2026-11-19T00:00:00Z",
            updated_at="2026-11-19T00:00:00Z",
            harness="claude_code",
            generation=1,
        )
    )
    cc_ctx = _apply_switch(
        db_conn,
        ag_ctx,
        agent_id,
        Harness.CLAUDE_CODE,
        leaving=RecordExtent("03167fad-ag", 100),
        arriving=RecordExtent("32718e04-cc", 200),
    )
    await activate_external_preparation(cc_ctx, agent_id)
    async with preparation_transaction(cc_ctx, agent_id) as store:
        state = await store.state()
        assert store.epoch == 8
        assert state.activation is not None
        assert (state.activation.source_kind, state.activation.source_id) == ("prior_epoch", "7")
        assert state.compact_version == 0
        assert state.hooks == ()
        assert not state.has_assistant_reply
    assert await _record_memory_turn(cc_ctx, agent_id, attempt_id="cc-e8") == ()


async def _assert_prior_activation(
    ctx: MeivaContext,
    agent_id: int,
    *,
    epoch: int,
    source_id: str,
    has_reply: bool,
    empty_hooks: bool = False,
) -> None:
    async with preparation_transaction(ctx, agent_id) as store:
        state = await store.state()
        assert store.epoch == epoch
        assert state.activation is not None
        assert (state.activation.source_kind, state.activation.source_id) == (
            "prior_epoch",
            source_id,
        )
        assert state.has_assistant_reply is has_reply
        if empty_hooks:
            assert state.compact_version == 0
            assert state.hooks == ()


@pytest.mark.usefixtures("expanded")
async def test_cross_harness_chain_preserves_same_session_and_resets_new_session(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ag_ctx = _setup(db_conn, aops_pool, unit_home, harness=Harness.ANTIGRAVITY)
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id, seq, harness, switched_by) "
        "VALUES (%s, 0, 'antigravity', 'birth')",
        (agent_id,),
    )
    db_conn.commit()
    await activate_external_preparation(ag_ctx, agent_id)
    assert await _record_memory_turn(ag_ctx, agent_id, attempt_id="e0", memory_path="ag.md") == ()
    await record_external_assistant_reply(ag_ctx, agent_id)

    cc_ctx = _apply_switch(
        db_conn, ag_ctx, agent_id, Harness.CLAUDE_CODE, leaving=RecordExtent("ag-1", 10)
    )
    await activate_external_preparation(cc_ctx, agent_id)
    assert await _record_memory_turn(cc_ctx, agent_id, attempt_id="e1", memory_path="cc.md") == ()
    await record_external_assistant_reply(cc_ctx, agent_id)

    cx_ctx = _apply_switch(
        db_conn, cc_ctx, agent_id, Harness.CODEX, leaving=RecordExtent("cc-1", 20)
    )
    await activate_external_preparation(cx_ctx, agent_id)
    assert await _record_memory_turn(cx_ctx, agent_id, attempt_id="e2", memory_path="cx.md") == ()

    cc_resume = _apply_switch(
        db_conn,
        cx_ctx,
        agent_id,
        Harness.CLAUDE_CODE,
        leaving=RecordExtent("cx-1", 30),
        arriving=RecordExtent("cc-1", 20),
    )
    await activate_external_preparation(cc_resume, agent_id)
    await _assert_prior_activation(cc_resume, agent_id, epoch=3, source_id="1", has_reply=True)
    assert await _record_memory_turn(cc_resume, agent_id, attempt_id="e3") == ("cc.md",)

    ag_new_session = _apply_switch(
        db_conn,
        cc_resume,
        agent_id,
        Harness.ANTIGRAVITY,
        leaving=RecordExtent("cc-1", 40),
        arriving=RecordExtent("ag-2", 0),
    )
    await activate_external_preparation(ag_new_session, agent_id)
    await _assert_prior_activation(
        ag_new_session, agent_id, epoch=4, source_id="3", has_reply=False, empty_hooks=True
    )
    assert await _record_memory_turn(ag_new_session, agent_id, attempt_id="e4") == ()

    cc_fresh = _apply_switch(
        db_conn,
        ag_new_session,
        agent_id,
        Harness.CLAUDE_CODE,
        leaving=RecordExtent("ag-2", 50),
        arriving=None,
    )
    await activate_external_preparation(cc_fresh, agent_id)
    await _assert_prior_activation(
        cc_fresh, agent_id, epoch=5, source_id="4", has_reply=False, empty_hooks=True
    )


@pytest.mark.usefixtures("expanded")
async def test_historical_multihop_backfill_without_activated_lineage_stays_blocked(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, cc_ctx = _setup(
        db_conn, aops_pool, unit_home, harness=Harness.CLAUDE_CODE, birth_version=False
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs"
        "(agent_id, seq, harness, session_id, switched_by, started_at, ended_at) "
        "VALUES (%s, 0, 'claude_code', NULL, 'backfill', "
        "now() - interval '15 days', now() - interval '10 days'), "
        "(%s, 1, 'antigravity', 'ag-legacy', 'user', "
        "now() - interval '10 days', now() - interval '1 day')",
        (agent_id, agent_id),
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id, seq, harness, session_id, switched_by) "
        "VALUES (%s, 2, 'claude_code', 'cc-legacy', 'user')",
        (agent_id,),
    )
    db_conn.commit()
    with pytest.raises(ExternalPreparationImportRequiredError, match="frozen historical import"):
        await activate_external_preparation(cc_ctx, agent_id)
    async with preparation_transaction(cc_ctx, agent_id) as store:
        assert store.epoch == 2
        assert (await store.state()).activation is None
    halted = db_conn.execute(
        "SELECT last_permanent_reject_reason FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone()
    assert halted == ("preparation_import_required",)
