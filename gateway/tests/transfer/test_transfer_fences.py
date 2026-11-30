# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import LiteralString
from uuid import UUID

import httpx
import psycopg
import pytest

from base import paths
from base.agents.model.birth_config import (
    EXTERNAL_PREPARATION_BIRTH_VERSION,
    EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
)
from base.api_contracts.agent_contract import Harness, HarnessBilling
from base.cluster.machine import gateway_auth_headers
from base.config.service_read import ConfigAuthority
from gateway.agents.transfer.authority import Operation, reserve_operation
from gateway.agents.transfer.router import CutoverConflictError, commit_cutover_blocking
from gateway.schemas.models import HarnessAvailability, HarnessModelOption
from gateway.tests.auth.gateway_config import gateway_test_client, gateway_test_config
from gateway.tests.support.runner_ops.ops_stub import RunnerOps
from gateway.tests.transfer.test_agent_transfer import (
    TwoRunnerCluster,
    seed_transfer_agent,
)
from gateway.tests.transfer.test_agent_transfer import two_runners as two_runners
from ops.agent_transfer.archive_io import pack_workspace
from ops.agent_transfer.claims import action_claim
from ops.agent_transfer.limits import workspace_transfer_limits_from_read_model
from ops.agent_transfer.local_generation import lock_workspace_generation
from ops.agent_transfer.results import abort_or_read
from ops.rpc_schemas import (
    OpEnvelope,
    OpResponse,
    OpStatus,
    TransferAgentRequest,
    TransferAgentResponse,
)

_SESSION = "01a182a6-b411-7c73-a6b1-02647427ab48"
_MODEL = "gpt-6.1-sol"


@dataclass(frozen=True)
class _CodexFiles:
    workspace: Path
    registry: Path
    rollout: Path
    index: Path
    threads: Path
    history: Path

    @classmethod
    def of(cls, home: Path, agent_id: int) -> _CodexFiles:
        provider = home.parent / ".codex"
        return cls(
            workspace=paths.workspace_path(home, agent_id),
            registry=paths.harness_sessions_dir(home=home) / f"{agent_id}.codex.json",
            rollout=provider / "sessions" / f"rollout-2026-11-30T00-00-00-{_SESSION}.jsonl",
            index=provider / "session_index.jsonl",
            threads=provider / "state_5.sqlite",
            history=provider / "thread_history_1.sqlite",
        )

    def set_generation(self, agent_id: int, text: str) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        _ = (self.workspace / "value.txt").write_text(text, encoding="utf-8")
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        _ = self.registry.write_text(
            json.dumps(
                {
                    "agent_id": agent_id,
                    "session_id": _SESSION,
                    "cwd": str(self.workspace),
                    "harness": "codex",
                    "generation": 0,
                    "model": _MODEL,
                    "created_at": "2026-11-30T00:00:00Z",
                    "updated_at": "2026-11-30T00:00:00Z",
                    "background": [],
                    "context_digests": {},
                }
            ),
            encoding="utf-8",
        )
        self.rollout.parent.mkdir(parents=True, exist_ok=True)
        _ = self.rollout.write_text(
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {"id": _SESSION, "cwd": str(self.workspace), "text": text},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        _ = self.index.write_text(
            json.dumps({"id": _SESSION, "thread_name": text}) + "\n", encoding="utf-8"
        )
        with closing(sqlite3.connect(self.threads)) as conn, conn:
            _ = conn.execute(
                "INSERT INTO threads(id, rollout_path, cwd, title) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET title = excluded.title",
                (_SESSION, str(self.rollout), str(self.workspace), text),
            )
        with closing(sqlite3.connect(self.history)) as conn, conn:
            _ = conn.execute(
                "INSERT INTO thread_history_projection_state VALUES (?, ?) "
                "ON CONFLICT(thread_id) DO UPDATE SET next_rollout_byte_offset = "
                "excluded.next_rollout_byte_offset",
                (_SESSION, self.rollout.stat().st_size),
            )

    def init_provider(self) -> None:
        self.rollout.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.threads)) as conn, conn:
            _ = conn.execute(
                "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT)"
            )
            _ = conn.execute("INSERT INTO threads(id, title) VALUES ('other-session', 'keep')")
        with closing(sqlite3.connect(self.history)) as conn, conn:
            _ = conn.execute(
                "CREATE TABLE thread_history_projection_state ("
                "thread_id TEXT PRIMARY KEY, next_rollout_byte_offset INTEGER NOT NULL)"
            )
            _ = conn.execute(
                "INSERT INTO thread_history_projection_state VALUES ('other-session', 999)"
            )

    def files(self, local_generation: Path) -> tuple[bytes, ...]:
        content = (
            self.workspace / "value.txt",
            self.registry,
            self.rollout,
            self.index,
            self.threads,
            self.history,
            local_generation,
        )
        return tuple(path.read_bytes() for path in content)

    def assert_generation(self, text: str) -> None:
        assert (self.workspace / "value.txt").read_text(encoding="utf-8") == text
        registry = json.loads(self.registry.read_text(encoding="utf-8"))
        assert (registry["session_id"], registry["cwd"]) == (_SESSION, str(self.workspace))
        rollout = json.loads(self.rollout.read_text(encoding="utf-8"))
        assert rollout["payload"] == {"id": _SESSION, "cwd": str(self.workspace), "text": text}
        index = self.index.read_text(encoding="utf-8").splitlines()
        assert [json.loads(line) for line in index] == [{"id": _SESSION, "thread_name": text}]
        assert _sqlite_rows(
            self.threads, "SELECT id, rollout_path, cwd, title FROM threads ORDER BY id"
        ) == [
            (_SESSION, str(self.rollout), str(self.workspace), text),
            ("other-session", None, None, "keep"),
        ]
        assert _sqlite_rows(
            self.history,
            "SELECT thread_id, next_rollout_byte_offset FROM thread_history_projection_state "
            "ORDER BY thread_id",
        ) == [(_SESSION, self.rollout.stat().st_size), ("other-session", 999)]


def _sqlite_rows(db: Path, query: LiteralString) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(query).fetchall()


def request_transfer(
    cluster: TwoRunnerCluster, agent_id: int, *, target: str, key: str
) -> TransferAgentResponse:
    response = cluster.client.post(
        f"/api/agents/{agent_id}/transfer", json={"to_machine": target, "operation_key": key}
    )
    assert response.status_code == 200, response.text
    return TransferAgentResponse.model_validate(response.json())


def dispatch_without_rpc_key(
    cluster: TwoRunnerCluster, runner: RunnerOps, kind: str, payload: dict[str, object]
) -> OpResponse:
    with httpx.Client(trust_env=False, timeout=10.0) as client:
        response = client.post(
            f"{runner.url}/ops",
            headers=gateway_auth_headers(cluster.client.app.state.gateway_access),
            json=OpEnvelope(kind=kind, payload=payload).model_dump(exclude_none=True),
        )
    _ = response.raise_for_status()
    return OpResponse.model_validate(response.json())


def _launches(conn: psycopg.Connection, agent_id: int) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT id, source FROM inbound_messages WHERE agent_id = %s AND kind = 'chat' "
        "AND starts_with(content, 'Cross-machine transfer from ') ORDER BY id",
        (agent_id,),
    ).fetchall()


def seed_codex_agent(cluster: TwoRunnerCluster, conn: psycopg.Connection) -> int:
    for runner in (cluster.runner_a, cluster.runner_b):
        cluster.client.app.state.harness_cache.store(
            runner.name,
            [
                HarnessAvailability(
                    harness=Harness.CODEX,
                    status="available",
                    reason="test destination probe",
                    launchable=True,
                    billing=HarnessBilling.SUBSCRIPTION,
                    models=[HarnessModelOption(id=_MODEL)],
                )
            ],
        )
    agent_id = seed_transfer_agent(conn, status="terminated", harness="codex")
    _ = conn.execute(
        "UPDATE agents_meta SET birth_config = jsonb_build_object('llm_model', %s::text, "
        "%s::text, %s::integer) WHERE id = %s",
        (
            _MODEL,
            EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
            EXTERNAL_PREPARATION_BIRTH_VERSION,
            agent_id,
        ),
    )
    conn.commit()
    return agent_id


def _placement(conn: psycopg.Connection, agent_id: int) -> tuple[object, ...] | None:
    return conn.execute(
        "SELECT machine, status, transfer_revision, workspace_generation, "
        "runtime_owner, runtime_generation FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone()


def generation_path(home: Path, agent_id: int) -> Path:
    return home / "transfer-generations" / str(agent_id)


def _first_transfer_actions(
    cluster: TwoRunnerCluster, agent_id: int, transfer_id: str
) -> list[tuple[RunnerOps, str, dict[str, object]]]:
    actions = [
        (runner, kind, payload)
        for runner, kinds in (
            (cluster.runner_a, ("workspace_transfer_finalize",)),
            (
                cluster.runner_b,
                (
                    "workspace_transfer_promote",
                    "workspace_transfer_ready",
                    "workspace_transfer_launch",
                    "workspace_transfer_finalize",
                ),
            ),
        )
        for kind in kinds
        for payload in runner.payloads(kind)
    ]
    assert len(actions) == 5
    actions.append(
        (
            cluster.runner_b,
            "workspace_transfer_abort",
            {"agent_id": agent_id, "transfer_id": transfer_id},
        )
    )
    return actions


def _assert_replay_and_conflict(
    cluster: TwoRunnerCluster, agent_id: int, first: TransferAgentResponse
) -> None:
    assert (
        request_transfer(cluster, agent_id, target=cluster.runner_b.name, key="transfer-one")
        == first
    )
    conflict = cluster.client.post(
        f"/api/agents/{agent_id}/transfer",
        json={
            "to_machine": cluster.runner_b.name,
            "operation_key": "transfer-one",
            "message": "changed request",
        },
    )
    assert conflict.status_code == 409, conflict.text
    assert "different transfer request" in conflict.json()["detail"]


def test_late_first_transfer_actions_cannot_mutate_the_third_generation(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection
) -> None:
    cluster = two_runners
    agent_id = seed_codex_agent(cluster, db_conn)
    src = _CodexFiles.of(cluster.home_a, agent_id)
    dst = _CodexFiles.of(cluster.home_b, agent_id)
    src.init_provider()
    dst.init_provider()

    src.set_generation(agent_id, "generation one")
    first = request_transfer(cluster, agent_id, target=cluster.runner_b.name, key="transfer-one")
    assert first.transfer_id is not None
    assert _placement(db_conn, agent_id) == (
        cluster.runner_b.name,
        "idling",
        1,
        first.transfer_id,
        None,
        None,
    )
    dst.assert_generation("generation one")
    assert len(_launches(db_conn, agent_id)) == 1
    actions = _first_transfer_actions(cluster, agent_id, first.transfer_id)
    _assert_replay_and_conflict(cluster, agent_id, first)
    assert len(_launches(db_conn, agent_id)) == 1

    dst.set_generation(agent_id, "generation two")
    second = request_transfer(cluster, agent_id, target=cluster.runner_a.name, key="transfer-two")
    assert _placement(db_conn, agent_id) == (
        cluster.runner_a.name,
        "idling",
        2,
        second.transfer_id,
        None,
        None,
    )
    src.assert_generation("generation two")
    assert len(_launches(db_conn, agent_id)) == 2
    src.set_generation(agent_id, "generation three")
    third = request_transfer(cluster, agent_id, target=cluster.runner_b.name, key="transfer-three")
    assert third.transfer_id is not None
    dst.assert_generation("generation three")

    src.set_generation(agent_id, "retained source evidence")
    owner, generation = UUID(int=7), UUID(int=8)
    _ = db_conn.execute(
        "UPDATE agents_meta SET runtime_owner = %s, runtime_generation = %s WHERE id = %s",
        (owner, generation, agent_id),
    )
    db_conn.commit()
    placement = (cluster.runner_b.name, "idling", 3, third.transfer_id, owner, generation)
    assert _placement(db_conn, agent_id) == placement
    _assert_late_actions_are_fenced(cluster, db_conn, agent_id, actions, first)
    _assert_history(db_conn, agent_id, first, second, third)


def _init_realtime_history(path: Path, thread_id: str) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        _ = conn.executescript(
            "CREATE TABLE thread_realtime_items ("
            "thread_id TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY (thread_id, item_id));"
            "CREATE TRIGGER thread_realtime_items_projection_cleanup "
            "AFTER DELETE ON thread_history_projection_state BEGIN "
            "DELETE FROM thread_realtime_items WHERE thread_id = OLD.thread_id; END;"
        )
        _ = conn.execute("INSERT INTO thread_realtime_items VALUES (?, 'event')", (thread_id,))


def test_empty_codex_projection_replaces_previous_generation(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection
) -> None:
    cluster = two_runners
    agent_id = seed_codex_agent(cluster, db_conn)
    src = _CodexFiles.of(cluster.home_a, agent_id)
    dst = _CodexFiles.of(cluster.home_b, agent_id)
    src.init_provider()
    dst.init_provider()
    src.set_generation(agent_id, "initial projection")
    _init_realtime_history(src.history, _SESSION)
    _init_realtime_history(dst.history, "other-session")
    _ = request_transfer(cluster, agent_id, target=cluster.runner_b.name, key="first-projection")
    _ = request_transfer(cluster, agent_id, target=cluster.runner_a.name, key="return-projection")
    assert _sqlite_rows(src.history, "SELECT thread_id, item_id FROM thread_realtime_items") == [
        (_SESSION, "event")
    ]

    with closing(sqlite3.connect(src.history)) as conn, conn:
        _ = conn.execute(
            "DELETE FROM thread_history_projection_state WHERE thread_id = ?", (_SESSION,)
        )
    transfer = request_transfer(
        cluster, agent_id, target=cluster.runner_b.name, key="empty-projection"
    )

    assert _sqlite_rows(
        dst.history,
        "SELECT thread_id, next_rollout_byte_offset FROM thread_history_projection_state",
    ) == [("other-session", 999)]
    assert _sqlite_rows(dst.history, "SELECT thread_id, item_id FROM thread_realtime_items") == [
        ("other-session", "event")
    ]
    assert _placement(db_conn, agent_id) == (
        cluster.runner_b.name,
        "idling",
        3,
        transfer.transfer_id,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("target_schema", "detail"),
    [
        (None, "additional_resume_state"),
        ("id TEXT, rollout_path TEXT, cwd TEXT, title TEXT", "primary key"),
        (
            "id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT CHECK (title <> 'source')",
            "CHECK constraint failed",
        ),
        (
            "id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, "
            "title TEXT REFERENCES titles(title) DEFERRABLE INITIALLY DEFERRED",
            "FOREIGN KEY constraint failed",
        ),
    ],
)
def test_codex_staging_rejects_an_incompatible_sqlite_schema(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    target_schema: LiteralString | None,
    detail: str,
) -> None:
    cluster = two_runners
    agent_id = seed_codex_agent(cluster, db_conn)
    src = _CodexFiles.of(cluster.home_a, agent_id)
    dst = _CodexFiles.of(cluster.home_b, agent_id)
    src.init_provider()
    dst.init_provider()
    src.set_generation(agent_id, "source")
    if target_schema is None:
        with closing(sqlite3.connect(src.threads)) as conn, conn:
            _ = conn.execute("ALTER TABLE threads ADD COLUMN additional_resume_state TEXT")
            _ = conn.execute(
                "UPDATE threads SET additional_resume_state = 'must survive' WHERE id = ?",
                (_SESSION,),
            )
    else:
        with closing(sqlite3.connect(dst.threads)) as conn, conn:
            _ = conn.execute("DROP TABLE threads")
            _ = conn.execute("CREATE TABLE titles (title TEXT PRIMARY KEY)")
            _ = conn.execute(f"CREATE TABLE threads ({target_schema})")

    placement = _placement(db_conn, agent_id)
    assert placement is not None
    response = cluster.client.post(
        f"/api/agents/{agent_id}/transfer",
        json={"to_machine": cluster.runner_b.name, "operation_key": "incompatible-store"},
    )

    assert response.status_code == 502, response.text
    assert detail in response.json()["detail"]
    assert _placement(db_conn, agent_id) == (placement[0], "idling", *placement[2:])
    committed = db_conn.execute(
        "SELECT 1 FROM runtime_transfer_results WHERE agent_id = %s AND state = 'COMMITTED'",
        (agent_id,),
    ).fetchone()
    assert committed is None
    assert not dst.workspace.exists()
    assert not dst.rollout.exists()
    assert not dst.registry.exists()
    assert _launches(db_conn, agent_id) == []


def _assert_late_actions_are_fenced(
    cluster: TwoRunnerCluster,
    conn: psycopg.Connection,
    agent_id: int,
    actions: list[tuple[RunnerOps, str, dict[str, object]]],
    first: TransferAgentResponse,
) -> None:
    src = _CodexFiles.of(cluster.home_a, agent_id)
    dst = _CodexFiles.of(cluster.home_b, agent_id)
    placement = _placement(conn, agent_id)
    launches = _launches(conn, agent_id)
    assert len(launches) == 3
    source_snapshot = src.files(generation_path(cluster.home_a, agent_id))
    target_snapshot = dst.files(generation_path(cluster.home_b, agent_id))
    for runner, kind, payload in actions:
        reply = dispatch_without_rpc_key(cluster, runner, kind, payload)
        assert reply.status == OpStatus.FAILED, (kind, reply)
        assert reply.result["reason"] == "transfer_conflict", (kind, reply)
        assert _placement(conn, agent_id) == placement
        assert _launches(conn, agent_id) == launches
        assert src.files(generation_path(cluster.home_a, agent_id)) == source_snapshot
        assert dst.files(generation_path(cluster.home_b, agent_id)) == target_snapshot

    assert (
        request_transfer(cluster, agent_id, target=cluster.runner_b.name, key="transfer-one")
        == first
    )
    assert _placement(conn, agent_id) == placement
    assert _launches(conn, agent_id) == launches
    assert dst.files(generation_path(cluster.home_b, agent_id)) == target_snapshot


def _assert_history(
    conn: psycopg.Connection,
    agent_id: int,
    first: TransferAgentResponse,
    second: TransferAgentResponse,
    third: TransferAgentResponse,
) -> None:
    rows = conn.execute(
        "SELECT transfer_id, state, source_revision, source_generation, expected_target_generation, "
        "staging_digest, ready, launched, action FROM runtime_transfer_results "
        "WHERE agent_id = %s ORDER BY source_revision",
        (agent_id,),
    ).fetchall()
    assert [row[:5] for row in rows] == [
        (first.transfer_id, "COMMITTED", 0, None, None),
        (second.transfer_id, "COMMITTED", 1, first.transfer_id, None),
        (third.transfer_id, "COMMITTED", 2, second.transfer_id, first.transfer_id),
    ]
    assert len({row[5] for row in rows if row[5] and len(row[5]) == 64}) == 3
    assert [row[6:] for row in rows] == [(True, True, None)] * 3


def test_claim_blocks_move_until_the_authorized_local_action_releases(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection
) -> None:
    cluster = two_runners
    agent_id = seed_transfer_agent(db_conn, status="terminated")
    first = request_transfer(cluster, agent_id, target=cluster.runner_b.name, key="transfer-one")
    assert first.transfer_id is not None
    pool = cluster.client.app.state.db_pool
    body = {"to_machine": cluster.runner_a.name, "operation_key": "transfer-two"}

    with (
        lock_workspace_generation(home=cluster.home_b, agent_id=agent_id) as local,
        action_claim(
            pool,
            agent_id=agent_id,
            transfer_id=first.transfer_id,
            action="finalize_target",
            machine=cluster.runner_b.name,
            generation=local.generation(),
        ),
    ):
        response = cluster.client.post(f"/api/agents/{agent_id}/transfer", json=body)
        assert response.status_code == 409, response.text
        assert "transfer action is still in progress" in response.json()["detail"]
        assert _placement(db_conn, agent_id) == (
            cluster.runner_b.name,
            "idling",
            1,
            first.transfer_id,
            None,
            None,
        )
        assert len(_launches(db_conn, agent_id)) == 1

    (payload,) = cluster.runner_b.payloads("workspace_transfer_finalize")
    for _ in range(2):
        reply = dispatch_without_rpc_key(
            cluster, cluster.runner_b, "workspace_transfer_finalize", payload
        )
        assert reply.status == OpStatus.COMPLETED, reply
        assert reply.result["cleaned"] is False
        assert paths.workspace_path(cluster.home_b, agent_id).is_dir()
    assert len(_launches(db_conn, agent_id)) == 1
    second = request_transfer(cluster, agent_id, target=cluster.runner_a.name, key="transfer-two")
    assert _placement(db_conn, agent_id) == (
        cluster.runner_a.name,
        "idling",
        2,
        second.transfer_id,
        None,
        None,
    )
    assert len(_launches(db_conn, agent_id)) == 2


def _stage_for_cutover(
    cluster: TwoRunnerCluster,
    conn: psycopg.Connection,
    config_authority: ConfigAuthority,
    agent_id: int,
    transfer_id: str,
) -> None:
    payload: dict[str, object] = {"agent_id": agent_id, "transfer_id": transfer_id}
    prepared = dispatch_without_rpc_key(
        cluster, cluster.runner_b, "workspace_transfer_prepare", payload
    )
    assert prepared.status == OpStatus.COMPLETED, prepared
    limits = workspace_transfer_limits_from_read_model(config_authority)
    _, bundle = pack_workspace(
        home=cluster.home_a,
        agent_id=agent_id,
        transfer_id=transfer_id,
        source_machine=cluster.runner_a.name,
        killed_shell_sessions=[],
        limits=limits,
    )
    digest = hashlib.sha256(bundle).hexdigest()
    _ = conn.execute(
        "UPDATE runtime_transfer_results SET sealed = true, source_cut = 2, source_digest = %s "
        "WHERE transfer_id = %s",
        (digest, transfer_id),
    )
    conn.commit()
    with cluster.client.app.state.agent_transfer_bundles.stage(transfer_id, bundle):
        imported = dispatch_without_rpc_key(
            cluster,
            cluster.runner_b,
            "workspace_transfer_import",
            {
                **payload,
                "bundle_path": f"/api/internal/agent-transfers/{transfer_id}/bundle",
                "bundle_bytes": len(bundle),
                "bundle_sha256": digest,
            },
        )
    assert imported.status == OpStatus.COMPLETED, imported


def test_aborted_cutover_retires_only_its_staging_on_repeated_abort(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    config_authority: ConfigAuthority,
) -> None:
    cluster = two_runners
    agent_id = seed_transfer_agent(db_conn, status="terminated", with_settled_incarnation=False)
    transfer_id = "99" * 16
    pool = cluster.client.app.state.db_pool
    source = paths.workspace_path(cluster.home_a, agent_id) / "source.txt"
    target = paths.workspace_path(cluster.home_b, agent_id) / "existing-target.txt"
    for file in (source, target):
        file.parent.mkdir(parents=True)
        _ = file.write_text(file.name, encoding="utf-8")
    registry = paths.harness_sessions_dir(home=cluster.home_b) / f"{agent_id}.codex.json"
    registry.parent.mkdir(parents=True)
    _ = registry.write_text("existing registry", encoding="utf-8")

    body = TransferAgentRequest(to_machine=cluster.runner_b.name, operation_key="cutover-conflict")
    ticket = reserve_operation(
        pool,
        Operation.of("cluster:administrator", agent_id, body),
        agent_id=agent_id,
        transfer_id=transfer_id,
        from_machine=cluster.runner_a.name,
        to_machine=cluster.runner_b.name,
        source_harness="meiva",
    )
    payload: dict[str, object] = {"agent_id": agent_id, "transfer_id": transfer_id}
    _stage_for_cutover(cluster, db_conn, config_authority, agent_id, transfer_id)
    _ = db_conn.execute(
        "UPDATE machines SET paused_at = clock_timestamp() WHERE name = %s",
        (cluster.runner_b.name,),
    )
    db_conn.commit()

    with pytest.raises(CutoverConflictError, match="became paused"):
        _ = commit_cutover_blocking(pool, ticket=ticket, body=body)
    placement = _placement(db_conn, agent_id)
    assert placement == (cluster.runner_a.name, "idling", 0, None, None, None)
    assert _launches(db_conn, agent_id) == []
    stage = target.parent.parent / f".transfer-{agent_id}-{transfer_id}"
    assert stage.is_dir()
    for _ in range(2):
        assert abort_or_read(pool, agent_id=agent_id, transfer_id=transfer_id).state == "ABORTED"
        aborted = dispatch_without_rpc_key(
            cluster, cluster.runner_b, "workspace_transfer_abort", payload
        )
        assert aborted.status == OpStatus.COMPLETED, aborted
        assert not stage.exists()
        assert _placement(db_conn, agent_id) == placement
        assert _launches(db_conn, agent_id) == []
        assert source.read_text(encoding="utf-8") == source.name
        assert target.read_text(encoding="utf-8") == target.name
        assert registry.read_text(encoding="utf-8") == "existing registry"


def test_compatible_gateway_leaves_transfer_disabled_on_the_baseline_schema(
    db_conn: psycopg.Connection,
) -> None:
    assert db_conn.execute("SELECT to_regclass('runtime_transfer_results')").fetchone() == (None,)
    agent_id = seed_transfer_agent(db_conn, status="terminated")
    with gateway_test_client(config=gateway_test_config(upload_recovery_enabled=False)) as client:
        response = client.post(
            f"/api/agents/{agent_id}/transfer",
            json={"to_machine": "runner-b", "operation_key": "needs-marker"},
        )
    assert response.status_code == 503, response.text
    assert "runtime-transfer-fence schema marker" in response.json()["detail"]
    assert db_conn.execute(
        "SELECT machine, status FROM agents_meta WHERE id = %s", (agent_id,)
    ).fetchone() == ("runner-a", "terminated")


def test_scheduled_transfer_replay_reads_receipt_before_running_precheck(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection
) -> None:
    cluster = two_runners
    agent_id = seed_transfer_agent(db_conn, status="terminated")
    url = f"/api/agents/{agent_id}/transfer/scheduled-attempt"
    body = {"source": "user", "to_machine": cluster.runner_b.name, "operation_key": "scheduled"}
    first = cluster.client.post(url, json=body)
    assert first.status_code == 200, first.text

    _ = db_conn.execute("UPDATE agents_meta SET status = 'running' WHERE id = %s", (agent_id,))
    db_conn.commit()
    placement = _placement(db_conn, agent_id)
    launches = _launches(db_conn, agent_id)
    replay = cluster.client.post(url, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert len(launches) == 1
    assert _launches(db_conn, agent_id) == launches
    assert _placement(db_conn, agent_id) == placement

    refused = cluster.client.post(
        url, json={**body, "to_machine": cluster.runner_a.name, "operation_key": "new-key"}
    )
    assert refused.status_code == 409, refused.text
    assert "currently running" in refused.json()["detail"]
    assert _launches(db_conn, agent_id) == launches
    assert _placement(db_conn, agent_id) == placement
