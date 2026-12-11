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
from base.agents.epochs.write import SwitchFacts, harness_switch
from base.agents.model.birth_config import (
    EXTERNAL_PREPARATION_BIRTH_VERSION,
    EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.preparation import HookCallPlan, HookPayload, HookState, HookUpdate
from base.config.tests.configuration import defaults, fixture_slices
from base.db.tests.identity_rows import create_agent
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import EXTERNAL_PREPARATION_MARKER
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError
from base.packages.plugins.extensions import ExtensionRegistry
from base.packages.plugins.loading import FaceMode
from base.packages.plugins.loading.faces import import_faces
from base.paths import external_preparation_journal_dir, harness_sessions_dir, workspace_dir

_MACHINE = "external-preparation-test"


def _setup(
    conn: psycopg.Connection, pool: AsyncConnectionPool, home: Path
) -> tuple[int, MeivaContext]:
    agent_id = create_agent(conn)
    owner = RuntimeIncarnation(agent_id, uuid4(), uuid4())
    _ = conn.execute(
        "INSERT INTO agents_meta "
        "(id, status, machine, harness, runtime_generation, runtime_owner, birth_config) "
        "VALUES (%s, 'running', %s, 'codex', %s, %s, %s) ON CONFLICT (id) DO UPDATE SET "
        "status = EXCLUDED.status, machine = EXCLUDED.machine, harness = EXCLUDED.harness, "
        "runtime_generation = EXCLUDED.runtime_generation, runtime_owner = EXCLUDED.runtime_owner, "
        "birth_config = EXCLUDED.birth_config",
        (
            agent_id,
            _MACHINE,
            owner.generation,
            owner.owner,
            Jsonb({EXTERNAL_PREPARATION_BIRTH_VERSION_KEY: EXTERNAL_PREPARATION_BIRTH_VERSION}),
        ),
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
        harness=Harness.CODEX,
        meiva_home=home,
        ops_pool=pool,
        original_incarnation=owner,
    )


async def test_journal_fallback_samples_before_locking_runtime(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    journal = await sample_preparation_journal(
        external_preparation_journal_dir(home=unit_home), agent_id, 0
    )
    journal.write("state", b'{"has_assistant_reply": true}')
    samples: list[Path] = []

    def read(path: Path) -> bytes | None:
        with db_conn.transaction():
            _ = db_conn.execute("SET LOCAL lock_timeout = '250ms'")
            assert db_conn.execute(
                "SELECT status FROM agents_meta WHERE id=%s FOR UPDATE", (agent_id,)
            ).fetchone() == ("running",)
        samples.append(path)
        return path.read_bytes()

    async with preparation_transaction(ctx, agent_id, read_journal=read) as store:
        assert store.postgres
        assert (await store.state()).has_assistant_reply
        await store.write_state(replace(await store.state(), has_assistant_reply=False))
        assert not (await store.state()).has_assistant_reply

    assert len(samples) == 1
    assert (
        samples[0].parent == external_preparation_journal_dir(home=unit_home) / str(agent_id) / "0"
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
    journal = await sample_preparation_journal(
        external_preparation_journal_dir(home=unit_home), agent_id, seed.epoch
    )
    async with async_write_transaction(aops_pool) as conn:
        with pytest.raises(ValueError, match="idle agent with no active writer"):
            _ = await import_legacy_preparation(conn, seed, journal=journal)
    _ = db_conn.execute(
        "UPDATE agents_meta SET status = %s WHERE id = %s",
        ("idling", agent_id),
    )
    db_conn.commit()
    async with async_write_transaction(aops_pool) as conn:
        assert await import_legacy_preparation(conn, seed, journal=journal)
        assert not await import_legacy_preparation(conn, seed, journal=journal)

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


async def test_confirmed_preparation_drops_bodies_and_preserves_receipts(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
    expanded: bool,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    calls: list[str] = []

    async def rank(plan: HookCallPlan) -> HookPayload:
        calls.append(plan.intent.key.provider_key())
        return {
            "hits": [
                {
                    "path": "test.md",
                    "description": "recall body",
                    "score": 0.99,
                    "chunk": "fixture-memory-text",
                }
            ],
            "present": ["test.md"],
        }

    async def prepare() -> str | None:
        return await prepare_external(
            ctx,
            agent_id,
            attempt_id="compact-me",
            turn=TurnFacts(("fixture-inbound-text",), True, False),
            dispatch=rank,
        )

    note = await prepare()
    assert note is not None and "test.md" in note
    await confirm_external(ctx, agent_id, attempt_id="compact-me")
    assert await prepare() is None
    await confirm_external(ctx, agent_id, attempt_id="compact-me")
    assert len(calls) == 1
    await _assert_terminal_receipt(ctx, agent_id, expected_key=calls[0])
    if expanded:
        documents = db_conn.execute(
            "SELECT document::text FROM runtime_external_preparation WHERE agent_id=%s",
            (agent_id,),
        ).fetchall()
        content = "".join(row[0] for row in documents)
    else:
        root = external_preparation_journal_dir(home=unit_home) / str(agent_id)
        content = "".join(path.read_text(encoding="utf-8") for path in root.rglob("*.json"))
    assert "fixture-inbound-text" not in content
    assert "fixture-memory-text" not in content


async def _assert_terminal_receipt(ctx: MeivaContext, agent_id: int, *, expected_key: str) -> None:
    async with preparation_transaction(ctx, agent_id, attempt_ids=("compact-me",)) as store:
        receipt = await store.attempt("compact-me")
        assert receipt is not None and receipt.confirmed and receipt.note_digest
        assert receipt.planned == () and receipt.deltas is receipt.note is None
        call_receipts = [call for hook in receipt.receipts for call in hook.calls]
        assert len(call_receipts) == 1
        assert call_receipts[0].result_digest is not None
        assert call_receipts[0].intent.key.provider_key() == expected_key
        assert not call_receipts[0].usage_unknown


@pytest.mark.usefixtures("expanded")
async def test_historical_preparation_blocks_first_wake_then_imports_once(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    _ = db_conn.execute("UPDATE agents_meta SET birth_config = NULL WHERE id=%s", (agent_id,))
    inbox = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id, content, status) "
        "VALUES(%s, 'unresolved', 'claimed') RETURNING id",
        (agent_id,),
    ).fetchone()
    assert inbox is not None
    db_conn.commit()
    calls: list[HookCallPlan] = []

    async def rank(plan: HookCallPlan) -> HookPayload:
        calls.append(plan)
        return {}

    async def prepare() -> str | None:
        return await prepare_external(
            ctx, agent_id, attempt_id="a", turn=TurnFacts(("next",), True, False), dispatch=rank
        )

    with pytest.raises(ExternalPreparationImportRequiredError, match="frozen historical import"):
        await activate_external_preparation(ctx, agent_id)
    with pytest.raises(ExternalPreparationImportRequiredError):
        _ = await prepare()
    assert calls == []
    seed = LegacyPreparationSeed.model_validate(
        {
            "agent_id": agent_id,
            "epoch": 0,
            "checkpoint_id": "exact-frozen-checkpoint",
            "compact_version": 1,
            "memory": {"window": 1, "injected_paths": ["legacy.md"]},
        }
    )
    journal = await sample_preparation_journal(
        external_preparation_journal_dir(home=unit_home), agent_id, seed.epoch
    )
    _ = db_conn.execute("UPDATE agents_meta SET status='idling' WHERE id=%s", (agent_id,))
    db_conn.commit()
    async with async_write_transaction(aops_pool) as conn:
        assert await import_legacy_preparation(conn, seed, journal=journal)
        assert not await import_legacy_preparation(conn, seed, journal=journal)
    _ = db_conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (agent_id,))
    db_conn.commit()
    await activate_external_preparation(ctx, agent_id)
    _ = await prepare()
    await confirm_external(ctx, agent_id, attempt_id="a")
    assert len(calls) == 1 and calls[0].inputs["exclude"] == ("legacy.md",)
    async with preparation_transaction(ctx, agent_id) as store:
        activation = (await store.state()).activation
        assert activation is not None
        assert activation.source_kind == "checkpoint"
        assert activation.source_id == "exact-frozen-checkpoint"
        assert [(item.row_id, item.attempt_id) for item in activation.unresolved_attempts] == [
            (inbox[0], f"inbound-{inbox[0]}")
        ]


@pytest.mark.parametrize("expanded", [False], indirect=True)
@pytest.mark.usefixtures("expanded")
async def test_offline_import_refuses_a_stale_local_journal_snapshot(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent, _ = _setup(db_conn, aops_pool, unit_home)
    with db_conn.transaction():
        _ = db_conn.execute("UPDATE agents_meta SET status='idling' WHERE id=%s", (agent,))
    first = LegacyPreparationSeed(
        agent_id=agent, epoch=0, compact_version=0, checkpoint_id="first-frozen"
    )
    second = LegacyPreparationSeed(
        agent_id=agent, epoch=0, compact_version=0, checkpoint_id="second-frozen"
    )
    root = external_preparation_journal_dir(home=unit_home)
    first_snapshot = await sample_preparation_journal(root, agent, 0)
    second_snapshot = await sample_preparation_journal(root, agent, 0)
    async with async_write_transaction(aops_pool) as conn:
        assert await import_legacy_preparation(conn, first, journal=first_snapshot)
    with pytest.raises(StaleIncarnationError, match="journal changed"):
        async with async_write_transaction(aops_pool) as conn:
            _ = await import_legacy_preparation(conn, second, journal=second_snapshot)
    saved = await sample_preparation_journal(root, agent, 0)
    async with async_write_transaction(aops_pool) as conn:
        assert not await import_legacy_preparation(conn, first, journal=saved)


async def test_assistant_reply_receipt_is_shared_with_a_later_invocation(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    await activate_external_preparation(ctx, agent_id)
    async with preparation_transaction(ctx, agent_id) as store:
        assert not (await store.state()).has_assistant_reply
    await record_external_assistant_reply(ctx, agent_id)
    async with preparation_transaction(replace(ctx), agent_id) as store:
        assert (await store.state()).has_assistant_reply


@pytest.mark.parametrize(
    ("birth_source", "previous_session", "activates"),
    [
        ("birth", False, True),
        ("birth", True, False),
        ("backfill", False, False),
    ],
    ids=["first-provider", "preexisting-provider", "unverified-history"],
)
async def test_preparation_activation_requires_a_proven_new_provider_after_switch(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    unit_home: Path,
    birth_source: str,
    previous_session: bool,
    activates: bool,
) -> None:
    agent_id, ctx = _setup(db_conn, aops_pool, unit_home)
    _ = db_conn.execute(
        "UPDATE agents_meta SET harness='meiva', birth_config=NULL WHERE id=%s", (agent_id,)
    )
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,'meiva',%s)",
        (agent_id, birth_source),
    )
    for statement, parameters in harness_switch(
        agent_id,
        SwitchFacts("codex", None, "user", None, leaving=None, arriving=None),
    ):
        _ = db_conn.execute(statement, parameters)
    db_conn.commit()
    if previous_session:
        registry = FileSessionRegistry(harness_sessions_dir(home=unit_home))
        registry.save(
            SessionRecord(
                agent_id=agent_id,
                session_id="existing-target-session",
                cwd=str(workspace_dir(agent_id, home=unit_home)),
                model="",
                created_at="2026-11-30T00:00:00Z",
                updated_at="2026-11-30T00:00:00Z",
                harness="codex",
                generation=1,
            )
        )
    if not activates:
        with pytest.raises(ExternalPreparationImportRequiredError):
            await activate_external_preparation(ctx, agent_id)
        async with preparation_transaction(ctx, agent_id) as store:
            assert (await store.state()).activation is None
        return
    await activate_external_preparation(ctx, agent_id)
    async with preparation_transaction(ctx, agent_id) as store:
        state = await store.state()
        assert store.epoch == 1
        assert state.activation is not None
        assert state.activation.source_kind == "first_provider_epoch"
        assert state.activation.source_id == "codex"
        assert state.hooks == ()
