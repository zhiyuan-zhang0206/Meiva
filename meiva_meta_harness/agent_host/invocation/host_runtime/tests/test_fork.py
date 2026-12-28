from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.peer_capability import SpawnAgentQuery
from base.api_contracts.identity import build_agent_uuid
from base.api_contracts.web.submissions import ForkSubmission
from base.db.sqlite.commit_signal import on_commit
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.failure import HarnessConfigurationError
from base.paths import harness_root, harness_sessions_dir
from meiva_meta_harness.agent_host.invocation.external.host_harness import (
    remove_claude_fork_stage,
    stage_claude_fork_transcript,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.birth import (
    ManagedBirthService,
    ManagedBirthState,
    UnfinishedBirthError,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    ChatBirthConfig,
    ForkOrigin,
    MeivaHarnessProfile,
    Move,
    NodeConfig,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.fork import (
    ForkCrossMachineError,
    ForkHarnessMismatchError,
    ForkRequest,
    ForkSourceNotFoundError,
    ForkUnavailableError,
    HostForkService,
    fork_error_status,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    RegistryConflictError,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import (
    record_hosted,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts

_CODEX_SID = "11111111-1111-7111-8111-111111111101"
_CLAUDE_SID = "11111111-1111-7111-8111-111111111102"
_AGY_SID = "11111111-1111-7111-8111-111111111103"


def _uuid(n: int) -> UUID:
    return build_agent_uuid(timestamp_ms=1_700_000_000_000 + n, random_bytes=n.to_bytes(10, "big"))


def _make_fake_meiva_exec(tmp_path: Path) -> Path:
    worktree_root = Path(__file__).resolve().parents[5]
    script = tmp_path / "fake-meiva-harness"
    _ = script.write_text(
        f"""#!{sys.executable}
import sys
sys.path.insert(0, {str(worktree_root)!r})
from meiva_harness.cli import main
raise SystemExit(main(sys.argv[1:]))
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _seed_meiva_db(meiva_home: Path, src_meiva: UUID) -> None:
    mh_db = harness_root(meiva_home) / "state" / "agents" / str(src_meiva) / "meiva_harness.db"
    mh_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(mh_db) as conn:
        _ = conn.execute("PRAGMA user_version = 1")
        _ = conn.executescript(
            """
            CREATE TABLE meiva_harness_checkpoints (
                thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
                parent_checkpoint_id TEXT, type TEXT, checkpoint TEXT NOT NULL, metadata TEXT NOT NULL,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
            ) STRICT, WITHOUT ROWID;
            CREATE TABLE meiva_harness_checkpoint_blobs (
                thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, channel TEXT NOT NULL,
                version TEXT NOT NULL, type TEXT NOT NULL, blob BLOB,
                PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
            ) STRICT, WITHOUT ROWID;
            CREATE TABLE meiva_harness_checkpoint_writes (
                thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL,
                task_id TEXT NOT NULL, task_path TEXT NOT NULL, idx INTEGER NOT NULL,
                channel TEXT NOT NULL, type TEXT, blob BLOB NOT NULL,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
            ) STRICT, WITHOUT ROWID;
            CREATE TABLE consumed_inputs (
                input_uuid TEXT PRIMARY KEY, inbox_id INTEGER NOT NULL CHECK (inbox_id > 0),
                input_key TEXT NOT NULL UNIQUE, claimed_at TEXT NOT NULL,
                checkpoint_id TEXT NOT NULL, consumed_at TEXT NOT NULL
            ) STRICT;
            """
        )
        _ = conn.execute(
            "INSERT INTO meiva_harness_checkpoints "
            "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
            "VALUES (?, '', 'cp-1', NULL, NULL, ?, ?)",
            (str(src_meiva), json.dumps({"id": "cp-1", "v": 4}), json.dumps({"step": 0})),
        )


def _seed_external_records(
    writes: HostLocalWrites, user_home: Path, ws_root: Path, agents: dict[str, UUID]
) -> Path:
    session_reg = FileSessionRegistry(harness_sessions_dir(home=writes.node.host_db.parent))
    codex_rollout = user_home / ".codex/sessions/2026/12/25" / f"rollout-test-{_CODEX_SID}.jsonl"
    codex_rollout.parent.mkdir(parents=True, exist_ok=True)
    _ = codex_rollout.write_text('{"type":"event"}\n')
    claude_rec = project_record_path(
        user_home / ".claude", ws_root / str(agents["claude"]), _CLAUDE_SID
    )
    claude_rec.parent.mkdir(parents=True, exist_ok=True)
    _ = claude_rec.write_text('{"type":"user"}\n')
    agy_rec = (
        user_home
        / ".gemini/antigravity-cli/brain"
        / _AGY_SID
        / ".system_generated/logs/transcript_full.jsonl"
    )
    agy_rec.parent.mkdir(parents=True, exist_ok=True)
    _ = agy_rec.write_text('{"type":"USER_INPUT"}\n')
    for key, sid, model, kind in (
        ("codex", _CODEX_SID, "gpt-6.2-sol", "codex"),
        ("claude", _CLAUDE_SID, "claude-sonnet-5-6", "claude_code"),
        ("agy", _AGY_SID, "gemini-4-neon-high", "antigravity"),
    ):
        session_reg.save(
            SessionRecord(
                agents[key].int, sid, str(ws_root / str(agents[key])), model, "t", "t", kind
            )
        )
    return claude_rec


@dataclass(slots=True)
class _ForkHostFixture:
    meiva_home: Path
    user_home: Path
    ws_root: Path
    claude_rec: Path
    registry: HostRegistry
    writes: HostLocalWrites
    agents: dict[str, UUID]
    running: set[UUID]
    woken: list[UUID]
    notified: list[UUID]
    locks: dict[UUID, asyncio.Lock]
    service: HostForkService


def _build_fork_host(tmp_path: Path) -> _ForkHostFixture:
    home, meiva_home, user_home, ws_root = (
        tmp_path / name for name in ("host", "meiva", "user", "workspaces")
    )
    for d in (home, meiva_home, user_home, ws_root):
        d.mkdir(parents=True)
    exe = _make_fake_meiva_exec(tmp_path)
    now = lambda: datetime(2026, 12, 25, tzinfo=UTC)  # noqa: E731
    registry = HostRegistry(home, darwin=sys.platform == "darwin", now=now)
    registry.seed(source_sha256="0" * 64)
    registry.load()
    agents = {
        "codex": _uuid(10),
        "claude": _uuid(11),
        "agy": _uuid(12),
        "bridge": _uuid(13),
        "unstarted": _uuid(14),
        "meiva": _uuid(15),
    }
    specs = (
        ("codex", Harness.CODEX, "gpt-6.2-sol", Runner.HOST),
        ("claude", Harness.CLAUDE_CODE, "claude-sonnet-5-6", Runner.HOST),
        ("agy", Harness.ANTIGRAVITY, "gemini-4-neon-high", Runner.HOST),
        ("bridge", Harness.CODEX, "gpt-6.2-sol", Runner.BRIDGE),
        ("unstarted", Harness.CODEX, "gpt-6.2-sol", Runner.HOST),
        ("meiva", Harness.MEIVA, "gemini-4-neon-high", Runner.HOST),
    )
    for key, harness, model, runner in specs:
        ws = ws_root / str(agents[key])
        ws.mkdir()
        profile = MeivaHarnessProfile(delivery="prefix") if harness is Harness.MEIVA else None
        registry.register(
            AgentConfig(
                agent=agents[key],
                workspace=ws,
                activate=True,
                runner=runner,
                harness=harness,
                model=model,
                label=f"src-{harness.value}",
                meiva_harness=profile,
            )
        )
    node = HostLocalNode(
        home.resolve(),
        home.resolve() / "host.db",
        "c",
        frozenset({"local", "peer"}),
        "local",
        sys.platform == "darwin",
        5.0,
        Lock(),
    )

    class _Wake:
        def wake(self, agent: UUID) -> None:
            _ = agent

    writes = HostLocalWrites(node, lambda _principal, _agent: True, _Wake())
    for agent in agents.values():
        (home / str(agent)).mkdir(parents=True, exist_ok=True)
        writes.activate(agent)
        record_hosted(writes.node.host_db, agent)
    claude_rec = _seed_external_records(writes, user_home, ws_root, agents)
    _seed_meiva_db(meiva_home, agents["meiva"])
    config = NodeConfig(
        node="local",
        cluster="c",
        port=9000,
        enable_sdk=True,
        workspace_root=ws_root,
        meiva_harness_executable=exe,
        codex=exe,
        claude=exe,
        antigravity=exe,
    )
    profiles = tuple(
        ChatBirthConfig(harness=h, executable=exe, workspace_root=ws_root) for h in Harness
    )
    seq = {"n": 100}

    def alloc() -> UUID:
        seq["n"] += 1
        return _uuid(seq["n"])

    async def register_child(entry: AgentConfig) -> None:
        (home / str(entry.agent)).mkdir(parents=True, exist_ok=True)
        writes.activate(entry.agent)
        record_hosted(writes.node.host_db, entry.agent)

    async def no_alias(_agent: UUID) -> int | None:
        return None

    births = ManagedBirthService(
        ManagedBirthState(config, profiles, registry),
        writes,
        None,  # type: ignore[arg-type]
        no_alias,
        now,
        alloc,
        register_child,
        asyncio.Event(),
    )
    running: set[UUID] = set()
    woken: list[UUID] = []
    notified: list[UUID] = []
    locks: dict[UUID, asyncio.Lock] = {}
    service = HostForkService(
        node="local",
        config=config,
        meiva_home=meiva_home,
        user_home=user_home,
        darwin=sys.platform == "darwin",
        environ=dict(os.environ),
        registry=registry,
        writes=writes,
        births=births,
        is_running=lambda a: a in running,
        active_harness=lambda a: registry.agents[a].harness,
        active_model=lambda e: e.model,
        active_effort=lambda e: e.reasoning_effort,
        alias_for=lambda _a: None,
        label_for=lambda a: registry.agents[a].label,
        other_hosts=frozenset({"peer"}),
        local_principal=OriginPrincipal("user:c"),
        agent_lock=lambda a: locks.setdefault(a, asyncio.Lock()),
        wake_agent=woken.append,
        notify_timeline=notified.append,
    )
    return _ForkHostFixture(
        meiva_home,
        user_home,
        ws_root,
        claude_rec,
        registry,
        writes,
        agents,
        running,
        woken,
        notified,
        locks,
        service,
    )


def test_fork_origin_validation_and_exclude_unset(tmp_path: Path) -> None:
    src = _uuid(1)
    child = _uuid(2)
    ws = tmp_path / "ws"
    ws.mkdir()

    plain = AgentConfig(
        agent=src, workspace=ws, activate=True, harness=Harness.CODEX, model="gpt-6.2-sol"
    )
    assert "fork_origin" not in json.loads(plain.model_dump_json(exclude_unset=True))

    with pytest.raises(ValidationError, match="forked from itself"):
        _ = AgentConfig(
            agent=src,
            workspace=ws,
            activate=True,
            harness=Harness.CODEX,
            model="gpt-6.2-sol",
            fork_origin=ForkOrigin(
                source_agent=src, source_harness=Harness.CODEX, source_session_id="sess-1"
            ),
        )
    with pytest.raises(ValidationError, match="must match"):
        _ = AgentConfig(
            agent=child,
            workspace=ws,
            activate=True,
            harness=Harness.CODEX,
            model="gpt-6.2-sol",
            fork_origin=ForkOrigin(
                source_agent=src,
                source_harness=Harness.CLAUDE_CODE,
                source_session_id="sess-1",
                source_workspace=ws,
            ),
        )
    with pytest.raises(ValidationError, match="source_session_id"):
        _ = AgentConfig(
            agent=child,
            workspace=ws,
            activate=True,
            harness=Harness.ANTIGRAVITY,
            model="gemini-4-neon-high",
            fork_origin=ForkOrigin(source_agent=src, source_harness=Harness.ANTIGRAVITY),
        )
    with pytest.raises(ValidationError, match="source_workspace"):
        _ = AgentConfig(
            agent=child,
            workspace=ws,
            activate=True,
            harness=Harness.CLAUDE_CODE,
            model="claude-sonnet-5-6",
            fork_origin=ForkOrigin(
                source_agent=src, source_harness=Harness.CLAUDE_CODE, source_session_id="sess-1"
            ),
        )


def test_claude_fork_stage_and_cleanup_never_touches_source(tmp_path: Path) -> None:
    provider_home = tmp_path / ".claude"
    src_ws = tmp_path / "src_ws"
    child_ws = tmp_path / "child_ws"
    src_ws.mkdir()
    child_ws.mkdir()
    src_id = "11111111-1111-7111-8111-111111111111"
    src_path = project_record_path(provider_home, src_ws, src_id)
    src_path.parent.mkdir(parents=True, exist_ok=True)
    _ = src_path.write_text('{"type":"user"}\n')
    stage_claude_fork_transcript(provider_home, src_ws, child_ws, src_id)
    staged = project_record_path(provider_home, child_ws, src_id)
    assert staged.is_file() and not staged.is_symlink()
    assert staged.read_text() == '{"type":"user"}\n'
    remove_claude_fork_stage(provider_home, src_ws, child_ws, src_id)
    assert not staged.exists()
    assert src_path.is_file()
    with pytest.raises(HarnessConfigurationError, match="not found"):
        stage_claude_fork_transcript(
            provider_home, src_ws, child_ws, "22222222-2222-7222-8222-222222222222"
        )


def test_host_fork_service_rejections(tmp_path: Path) -> None:
    fx = _build_fork_host(tmp_path)

    async def run() -> None:
        with pytest.raises(ForkCrossMachineError) as exc_cm:
            _ = await fx.service.fork(ForkRequest(source_agent=fx.agents["codex"], machine="peer"))
        assert fork_error_status(exc_cm.value) == 400
        with pytest.raises(ForkHarnessMismatchError) as exc_hm:
            _ = await fx.service.fork(
                ForkRequest(source_agent=fx.agents["codex"], harness=Harness.CLAUDE_CODE)
            )
        assert fork_error_status(exc_hm.value) == 400
        with pytest.raises(ForkUnavailableError):
            _ = await fx.service.fork(ForkRequest(source_agent=fx.agents["bridge"]))
        with pytest.raises(ForkUnavailableError):
            _ = await fx.service.fork(ForkRequest(source_agent=fx.agents["unstarted"]))
        with pytest.raises(ForkSourceNotFoundError) as exc_nf:
            _ = await fx.service.fork(ForkRequest(source_agent=_uuid(999)))
        assert fork_error_status(exc_nf.value) == 404

    asyncio.run(run())


def test_host_fork_service_all_harnesses(tmp_path: Path) -> None:
    fx = _build_fork_host(tmp_path)

    async def run() -> None:
        for key, expected_sid in (
            ("codex", _CODEX_SID),
            ("claude", _CLAUDE_SID),
            ("agy", _AGY_SID),
            ("meiva", None),
        ):
            src = fx.agents[key]
            res = await fx.service.fork(ForkRequest(source_agent=src, prompt="Continue here"))
            assert res.status == "forked"
            assert res.entry is not None
            assert res.entry.fork_origin is not None
            assert res.entry.fork_origin.source_agent == src
            assert res.entry.fork_origin.source_session_id == expected_sid
            assert res.entry.label == f"Fork of src-{res.entry.harness.value}"
            assert res.entry.workspace != fx.registry.agents[src].workspace
            if key == "claude":
                staged = project_record_path(
                    fx.user_home / ".claude", res.entry.workspace, _CLAUDE_SID
                )
                with fx.claude_rec.open("a") as fh:
                    _ = fh.write('{"type":"user","turn":2}\n')
                stage_claude_fork_transcript(
                    fx.user_home / ".claude",
                    fx.registry.agents[src].workspace,
                    res.entry.workspace,
                    _CLAUDE_SID,
                )
                assert staged.read_text() == '{"type":"user"}\n'
            if key == "meiva":
                db = (
                    harness_root(fx.meiva_home)
                    / "state/agents"
                    / str(res.entry.agent)
                    / "meiva_harness.db"
                )
                assert db.is_file()

    asyncio.run(run())


def test_host_fork_service_schedules_at_turn_boundary(tmp_path: Path) -> None:
    fx = _build_fork_host(tmp_path)
    src_codex = fx.agents["codex"]

    async def run() -> None:
        fx.running.add(src_codex)
        scheduled = await fx.service.fork(
            ForkRequest(source_agent=src_codex, label="Turn-End Fork")
        )
        assert scheduled.status == "scheduled"
        assert scheduled.alias is None
        assert scheduled.agent not in fx.registry.agents
        assert fx.service.has_pending(src_codex)
        assert fx.woken == [src_codex]
        assert await fx.service.drain_pending(src_codex) is False
        fx.running.discard(src_codex)

        with fx.writes.local_turn_transaction(src_codex, write=True) as (conn, _):
            _ = conn.execute(
                "INSERT INTO host_open_turn "
                "(singleton, harness, session_id, provider_turn_id, started_at, active_at) "
                "VALUES (1, 'codex', ?, 'turn-1', 't', 't')",
                (_CODEX_SID,),
            )
        assert await fx.service.drain_pending(src_codex) is False
        with fx.writes.local_turn_transaction(src_codex, write=True) as (conn, _):
            _ = conn.execute("DELETE FROM host_open_turn")

        events: list[str] = []
        async with fx.locks.setdefault(src_codex, asyncio.Lock()):
            assert await fx.service.drain_pending(src_codex) is True
            events.append("fork" if scheduled.agent in fx.registry.agents else "missing")
            events.append("switch")
        assert events == ["fork", "switch"]
        assert not fx.service.has_pending(src_codex)
        assert fx.registry.agents[scheduled.agent].harness is Harness.CODEX

    asyncio.run(run())


def test_host_fork_service_scheduled_final_refusal(tmp_path: Path) -> None:
    fx = _build_fork_host(tmp_path)
    src_codex = fx.agents["codex"]
    src_unstarted = fx.agents["unstarted"]

    async def run() -> None:
        held_lock = fx.locks.setdefault(src_codex, asyncio.Lock())
        await held_lock.acquire()
        try:
            lock_sched = await fx.service.fork(
                ForkRequest(source_agent=src_codex, label="WhileLocked")
            )
            assert lock_sched.status == "scheduled"
        finally:
            held_lock.release()
        _ = fx.registry.set_moving(
            src_codex,
            Move(transfer_id="0" * 32, target="peer", workspace=fx.ws_root / "moved", message="m"),
        )
        assert await fx.service.drain_pending(src_codex) is True
        assert not fx.service.has_pending(src_codex)
        assert src_codex in fx.notified
        fx.registry.set_moving(src_codex, None)

        fx.running.add(src_unstarted)
        bad_sched = await fx.service.fork(
            ForkRequest(source_agent=src_unstarted, label="NoSession")
        )
        assert bad_sched.status == "scheduled"
        fx.running.discard(src_unstarted)
        assert await fx.service.drain_pending(src_unstarted) is True
        assert not fx.service.has_pending(src_unstarted)
        with fx.writes.local_turn_transaction(src_unstarted, write=False) as (conn, _):
            facts = read_inbound_facts(conn, src_unstarted, after_id=0, limit=10)
        failed = [
            f for f in facts if f.receipt.operation_key.value == f"fork-failed:{bad_sched.agent}"
        ]
        assert len(failed) == 1
        assert "NoSession" in failed[0].content

    asyncio.run(run())


def _forked_state(fx: _ForkHostFixture, key: str, child: UUID) -> Path:
    """What a fork of `key` copies for its child before the child is registered."""
    if key == "meiva":
        return harness_root(fx.meiva_home) / "state/agents" / str(child) / "meiva_harness.db"
    return project_record_path(
        fx.user_home / ".claude", (fx.ws_root / str(child)).resolve(), _CLAUDE_SID
    )


@pytest.mark.parametrize("key", ["claude", "meiva"])
async def test_a_fork_that_is_registered_but_cannot_start_keeps_its_state(
    tmp_path: Path, key: str
) -> None:
    fx = _build_fork_host(tmp_path)
    child = _uuid(101)
    _ = (tmp_path / "host" / str(child)).write_text("where its state directory belongs")

    with pytest.raises(UnfinishedBirthError) as failed:
        _ = await fx.service.fork(ForkRequest(source_agent=fx.agents[key]))

    assert failed.value.agent == child and "File exists" in str(failed.value)
    assert fork_error_status(failed.value) == 503  # with the message, for the user who forks
    assert child in fx.registry.agents
    assert _forked_state(fx, key, child).is_file()


@pytest.mark.parametrize("key", ["claude", "meiva"])
async def test_a_fork_that_may_be_registered_keeps_its_state(tmp_path: Path, key: str) -> None:
    fx = _build_fork_host(tmp_path)
    child = _uuid(101)

    def fail(committed: Path) -> None:
        if committed == fx.registry.database:
            raise sqlite3.OperationalError("disk I/O error")

    with on_commit(fail), pytest.raises(sqlite3.OperationalError):
        _ = await fx.service.fork(ForkRequest(source_agent=fx.agents[key]))

    assert child in fx.registry.agents
    assert _forked_state(fx, key, child).is_file()


@pytest.mark.parametrize("key", ["claude", "meiva"])
async def test_a_fork_that_is_not_registered_leaves_no_state(tmp_path: Path, key: str) -> None:
    fx = _build_fork_host(tmp_path)
    child = _uuid(101)
    taken = AgentConfig(agent=child, workspace=fx.ws_root / "taken", activate=False)
    taken.workspace.mkdir()
    fx.registry.register(taken)

    with pytest.raises(RegistryConflictError):
        _ = await fx.service.fork(ForkRequest(source_agent=fx.agents[key]))

    assert fx.registry.entry(child) == taken
    assert not _forked_state(fx, key, child).exists()
    assert not (fx.ws_root / str(child)).exists()


def test_spawn_query_and_fork_submission_contracts() -> None:
    with pytest.raises(ValidationError):
        _ = SpawnAgentQuery.model_validate({"caller": str(_uuid(1))})
    q = SpawnAgentQuery.model_validate({"caller": str(_uuid(1)), "fork_from": "42"})
    assert q.fork_from == "42"
    assert q.model is None and q.label is None
    sub = ForkSubmission.model_validate({"label": "Branch A", "prompt": "try approach B"})
    assert sub.label == "Branch A"
    assert sub.prompt == "try approach B"
