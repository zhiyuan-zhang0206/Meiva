from __future__ import annotations

from pathlib import Path
from shutil import copyfile

import psycopg
import pytest
from fastapi.testclient import TestClient
from zstandard import ZstdCompressor

from base.api_contracts.agent_contract import Harness, HarnessBilling
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.paths import harness_sessions_dir
from gateway.schemas.models import HarnessAvailability, HarnessModelOption
from gateway.tests.auth.gateway_config import (
    GatewayTestClient,
    gateway_test_client,
    spawn_via_http,
)
from gateway.tests.support.runner_ops.ops_stub import completed, launched, runner_ops

pytestmark = pytest.mark.usefixtures("gateway_local_runner")


def _seed_harnesses(client: GatewayTestClient) -> None:
    machine = client.app.state.machine.name()
    client.app.state.harness_cache.store(
        machine,
        [
            HarnessAvailability(
                harness=Harness.MEIVA,
                status="available",
                reason="built-in",
                launchable=True,
                billing=HarnessBilling.API,
            ),
            HarnessAvailability(
                harness=Harness.ANTIGRAVITY,
                status="available",
                reason="signed in",
                launchable=True,
                billing=HarnessBilling.SUBSCRIPTION,
                models=[
                    HarnessModelOption(
                        id="gemini-4-argon",
                        reasoning_effort_options=["low", "medium", "high"],
                        reasoning_effort_default="high",
                    ),
                    HarnessModelOption(
                        id="gpt-oss-120b",
                        reasoning_effort_options=["medium"],
                        reasoning_effort_default="medium",
                    ),
                ],
            ),
            HarnessAvailability(
                harness=Harness.CODEX,
                status="available",
                reason="signed in",
                launchable=True,
                billing=HarnessBilling.SUBSCRIPTION,
                models=[
                    HarnessModelOption(
                        id="gpt-6.1-terra",
                        reasoning_effort_options=["low", "medium", "high", "ultra"],
                        reasoning_effort_default="low",
                    )
                ],
            ),
            HarnessAvailability(
                harness=Harness.CLAUDE_CODE,
                status="unavailable",
                reason="not signed in",
                launchable=False,
                billing=HarnessBilling.SUBSCRIPTION,
            ),
        ],
    )


def _checkpoint(conn: psycopg.Connection, agent_id: int) -> str:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, type, "
            "checkpoint, metadata) VALUES (%s, '', 'ckpt-1', 'x', '{}'::jsonb, '{}'::jsonb)",
            (str(agent_id),),
        )
    conn.commit()
    return "ckpt-1"


def _harness(conn: psycopg.Connection, agent_id: int) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT harness FROM agents_meta WHERE id = %s", (agent_id,))
        row = cur.fetchone()
    assert row is not None
    return row[0]


def _install_paginated_ancestor(fixtures: Path, rollouts: Path, history_mode: str) -> None:
    if history_mode not in ("paginated_fork", "compressed_ancestor"):
        return
    root = fixtures / "basic/rollout.jsonl"
    ancestor = rollouts / "rollout-2026-11-12T08-56-26-01a1cef8-fc70-77a0-a68c-ed481c6ed343.jsonl"
    if history_mode == "compressed_ancestor":
        _ = ancestor.with_suffix(".jsonl.zst").write_bytes(
            ZstdCompressor().compress(root.read_bytes())
        )
    else:
        _ = copyfile(root, ancestor)


def _agent_count(conn: psycopg.Connection) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM agents")
        row = cur.fetchone()
    assert row is not None
    return row[0]


def _newest_agent(conn: psycopg.Connection) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT max(id) FROM agents")
        row = cur.fetchone()
    assert row is not None and row[0] is not None
    return int(row[0])


def _spawn(client: TestClient, body: dict[str, object]) -> int:
    # meiva:note
    # These cases used to reach the row through a launch the runner refused, with
    # antigravity as the standing example of a harness without a launcher. The release
    # that gave antigravity its launcher removed that example, so the row is reached
    # the ordinary way; the refused-launch receipt keeps its own coverage in
    # `tests/lifecycle/test_spawn_forward.py` and `tests/test_agents_endpoints.py`.
    # meiva:link base/agents/docs/harness/harness.md
    response = spawn_via_http(client, {"spawner": "user", **body})
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


class TestSpawnHarness:
    def test_spawn_records_the_requested_harness(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            _seed_harnesses(client)
            agent = _spawn(
                client,
                {
                    "config": {
                        "harness": "antigravity",
                        "llm_model": "gemini-4-argon",
                        "reasoning_effort": "high",
                    },
                },
            )
        assert _harness(db_conn, agent) == "antigravity"

    def test_uncatalogued_probed_model_spawns_on_external_harness(
        self, db_conn: psycopg.Connection
    ) -> None:
        with gateway_test_client() as client:
            _seed_harnesses(client)
            agent = _spawn(
                client,
                {
                    "config": {
                        "harness": "antigravity",
                        "llm_model": "gpt-oss-120b",
                        "reasoning_effort": "medium",
                    },
                },
            )
        with db_conn.cursor() as cur:
            cur.execute("SELECT config_overlay FROM agents_meta WHERE id = %s", (agent,))
            row = cur.fetchone()
        assert row is not None
        assert row[0]["llm_model"] == "gpt-oss-120b"
        assert row[0]["reasoning_effort"] == "medium"

    def test_cold_cache_external_spawn_probes_runner_once_and_checks_the_named_effort(
        self, db_conn: psycopg.Connection
    ) -> None:
        probe_payload = {
            "machine": "remote-probe",
            "harnesses": [
                {"harness": "meiva", "status": "available", "reason": "built-in"},
                {
                    "harness": "codex",
                    "status": "available",
                    "reason": "signed in",
                    "models": [
                        {
                            "id": "gpt-6.1-terra",
                            "reasoning_effort_options": ["low", "high", "ultra"],
                            "reasoning_effort_default": "low",
                        }
                    ],
                },
            ],
        }
        replies = {
            "harness_probe": completed(probe_payload),
            "spawn-launch": launched,
            "launch-reconcile": completed({"wake_published": False}),
        }
        with (
            runner_ops(db_conn, "remote-probe", replies) as remote,
            gateway_test_client() as client,
        ):
            first = _spawn(
                client,
                {
                    "machine": "remote-probe",
                    "config": {
                        "harness": "codex",
                        "llm_model": "gpt-6.1-terra",
                        "reasoning_effort": "low",
                    },
                },
            )
            second = _spawn(
                client,
                {
                    "machine": "remote-probe",
                    "config": {
                        "harness": "codex",
                        "llm_model": "gpt-6.1-terra",
                        "reasoning_effort": "ultra",
                    },
                },
            )
            assert len(remote.calls_of("harness_probe")) == 1
        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT birth_config, config_overlay FROM agents_meta WHERE id = %s", (first,)
            )
            first_row = cur.fetchone()
            assert first_row is not None
            first_birth, first_overlay = first_row
            cur.execute("SELECT config_overlay FROM agents_meta WHERE id = %s", (second,))
            second_row = cur.fetchone()
        assert first_birth is not None
        assert first_birth["harness_model_selection"] == 1
        assert first_overlay["reasoning_effort"] == "low"
        assert first_overlay["llm_model"] == "gpt-6.1-terra"
        assert second_row is not None
        assert second_row[0]["reasoning_effort"] == "ultra"

    def test_unprobed_model_or_effort_is_rejected_without_creating_an_agent(
        self, db_conn: psycopg.Connection
    ) -> None:
        before = _agent_count(db_conn)
        with gateway_test_client() as client:
            _seed_harnesses(client)
            bad_model = spawn_via_http(
                client,
                {
                    "spawner": "user",
                    "config": {
                        "harness": "codex",
                        "llm_model": "gpt-6.1-sol",
                        "reasoning_effort": "medium",
                    },
                },
            )
            bad_effort = spawn_via_http(
                client,
                {
                    "spawner": "user",
                    "config": {
                        "harness": "codex",
                        "llm_model": "gpt-6.1-terra",
                        "reasoning_effort": "xhigh",
                    },
                },
            )
        assert bad_model.status_code == 400
        assert bad_model.json()["reason"] == "invalid_model_config"
        assert bad_effort.status_code == 400
        assert bad_effort.json()["reason"] == "invalid_model_config"
        assert _agent_count(db_conn) == before

    def test_unavailable_probed_harness_is_rejected_without_creating_an_agent(
        self, db_conn: psycopg.Connection
    ) -> None:
        before = _agent_count(db_conn)
        with gateway_test_client() as client:
            _seed_harnesses(client)
            response = spawn_via_http(
                client,
                {
                    "spawner": "user",
                    "config": {"harness": "claude_code", "llm_model": "claude-opus-4-6"},
                },
            )
        assert response.status_code == 400
        assert response.json()["reason"] == "harness_not_launchable"
        assert _agent_count(db_conn) == before

    def test_spawn_without_a_harness_runs_the_builtin_runtime(
        self, db_conn: psycopg.Connection
    ) -> None:
        with gateway_test_client() as client:
            agent = spawn_via_http(
                client,
                {
                    "spawner": "user",
                    "config": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
                },
            ).json()["id"]
        assert _harness(db_conn, agent) == "meiva"

    def test_root_spawn_without_model_is_rejected(self, db_conn: psycopg.Connection) -> None:
        before = _agent_count(db_conn)
        with gateway_test_client() as client:
            response = spawn_via_http(client, {"spawner": "user"}, raw=True)
        assert response.status_code == 422
        assert _agent_count(db_conn) == before

    def test_unknown_harness_is_rejected_without_creating_an_agent(
        self, db_conn: psycopg.Connection
    ) -> None:
        before = _agent_count(db_conn)
        with gateway_test_client() as client:
            response = spawn_via_http(
                client,
                {
                    "spawner": "user",
                    "config": {
                        "harness": "claude-code",
                        "llm_model": "deepseek-flash",
                        "reasoning_effort": "max",
                    },
                },
            )
        assert response.status_code == 422
        assert _agent_count(db_conn) == before

    def test_a_top_level_harness_field_and_a_null_harness_are_rejected(
        self, db_conn: psycopg.Connection
    ) -> None:
        before = _agent_count(db_conn)
        with gateway_test_client() as client:
            old_field = spawn_via_http(
                client,
                {
                    "spawner": "user",
                    "harness": "codex",
                    "config": {"llm_model": "gpt-6.1-terra", "reasoning_effort": "medium"},
                },
            )
            null_harness = spawn_via_http(
                client,
                {
                    "spawner": "user",
                    "config": {
                        "harness": None,
                        "llm_model": "deepseek-flash",
                        "reasoning_effort": "max",
                    },
                },
            )
        assert old_field.status_code == 422
        assert null_harness.status_code == 422
        assert _agent_count(db_conn) == before

    def test_the_harness_is_stored_in_its_column_only(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            _seed_harnesses(client)
            agent = _spawn(
                client,
                {
                    "config": {
                        "harness": "codex",
                        "llm_model": "gpt-6.1-terra",
                        "reasoning_effort": "medium",
                    }
                },
            )
        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT config_overlay, birth_config FROM agents_meta WHERE id = %s", (agent,)
            )
            row = cur.fetchone()
        assert row is not None
        assert "harness" not in row[0]
        assert "harness" not in row[1]

    def test_fork_inherits_the_source_harness_through_http(
        self, db_conn: psycopg.Connection
    ) -> None:
        with gateway_test_client() as client:
            source = _spawn(
                client,
                {
                    "config": {
                        "harness": "meiva",
                        "llm_model": "deepseek-flash",
                        "reasoning_effort": "max",
                    }
                },
            )
            _checkpoint(db_conn, source)
            fork = _spawn(client, {"fork_from": source})
        assert _harness(db_conn, source) == "meiva"
        assert _harness(db_conn, fork) == "meiva"

    def test_fork_of_an_external_harness_is_rejected_through_http(
        self, db_conn: psycopg.Connection
    ) -> None:
        with gateway_test_client() as client:
            _seed_harnesses(client)
            source = _spawn(
                client,
                {
                    "config": {
                        "harness": "antigravity",
                        "llm_model": "gemini-4-argon",
                        "reasoning_effort": "high",
                    },
                },
            )
            _checkpoint(db_conn, source)
            before = _agent_count(db_conn)
            response = spawn_via_http(client, {"spawner": "user", "fork_from": source})
        assert response.status_code == 400
        body = response.json()
        assert body["reason"] == "fork_harness_mismatch"
        assert "no supported fork entry" in body["detail"]
        assert _agent_count(db_conn) == before

    @pytest.mark.parametrize(
        "history_mode",
        ["paginated", "paginated_fork", "compressed_ancestor", "missing_ancestor", "legacy", None],
    )
    def test_fork_of_a_same_machine_external_harness_checks_provider_source(
        self, db_conn: psycopg.Connection, unit_home: Path, history_mode: str | None
    ) -> None:
        with gateway_test_client() as client:
            _seed_harnesses(client)
            source = _spawn(
                client,
                {
                    "config": {
                        "harness": "codex",
                        "llm_model": "gpt-6.1-terra",
                        "reasoning_effort": "high",
                    },
                },
            )
            fixtures = (
                Path(__file__).resolve().parents[3]
                / "base/lm/harness/codex/transcript/tests/fixtures"
            )
            session_id, fixture = (
                ("01a1d14b-0f88-7ee3-8636-d3b8c1507a76", "rollout/session.jsonl")
                if history_mode == "legacy"
                else ("01a1cef8-fc70-77a0-a68c-ed481c6ed343", "basic/rollout.jsonl")
            )
            if history_mode in ("paginated_fork", "compressed_ancestor", "missing_ancestor"):
                session_id, fixture = (
                    "01a229bf-4000-7003-8f2b-d10e303519a3",
                    "fork/paginated-rollout.jsonl",
                )
            FileSessionRegistry(harness_sessions_dir(home=unit_home)).save(
                SessionRecord(
                    source,
                    session_id,
                    str(unit_home / "workspaces" / str(source)),
                    "gpt-6.1-terra",
                    "2026-11-29T00:00:00Z",
                    "2026-11-29T00:00:00Z",
                    "codex",
                    1,
                )
            )
            if history_mode is not None:
                rollouts = unit_home / "codex/sessions/2026/11/29"
                rollouts.mkdir(parents=True)
                _ = copyfile(
                    fixtures / fixture, rollouts / f"rollout-2026-11-29T00-00-00-{session_id}.jsonl"
                )
                _install_paginated_ancestor(fixtures, rollouts, history_mode)

            before = _agent_count(db_conn)
            response = spawn_via_http(
                client, {"spawner": "user", "fork_from": source}, key="stale-fork-locator"
            )
            children = db_conn.execute(
                "SELECT id FROM agents_meta WHERE fork_source_agent_id = %s", (source,)
            ).fetchall()
            if history_mode not in (None, "missing_ancestor"):
                assert response.status_code == 201, response.text
                child = response.json()["id"]
                assert _agent_count(db_conn) == before + 1
                assert children == [(child,)]
                return

            assert response.status_code == 409, response.text
            assert response.json()["reason"] == "fork_source_empty"
            assert "no readable codex session" in response.json()["detail"]
            assert _agent_count(db_conn) == before
            assert children == []

    def test_fork_naming_another_harness_is_rejected(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            source = spawn_via_http(
                client,
                {
                    "spawner": "user",
                    "config": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
                },
            ).json()["id"]
            _checkpoint(db_conn, source)
            response = spawn_via_http(
                client,
                {"spawner": "user", "fork_from": source, "config": {"harness": "claude_code"}},
            )
        assert response.status_code == 400
        body = response.json()
        assert body["reason"] == "fork_harness_mismatch"
        assert "keeps its source's harness" in body["detail"]

    def test_fork_naming_its_own_harness_is_not_refused(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            source = _spawn(
                client,
                {
                    "config": {
                        "harness": "meiva",
                        "llm_model": "deepseek-flash",
                        "reasoning_effort": "max",
                    }
                },
            )
            _checkpoint(db_conn, source)
            fork = _spawn(client, {"fork_from": source, "config": {"harness": "meiva"}})
        assert _harness(db_conn, fork) == "meiva"

    def test_agent_spawner_uses_explicit_model_and_inherits_harness(
        self, db_conn: psycopg.Connection
    ) -> None:
        with gateway_test_client() as client:
            _seed_harnesses(client)
            parent = _spawn(
                client,
                {
                    "config": {
                        "harness": "antigravity",
                        "llm_model": "gemini-4-argon",
                        "reasoning_effort": "high",
                    },
                },
            )
            child_resp = spawn_via_http(
                client,
                {"spawner": f"agent:{parent}", "config": {"llm_model": "gemini-4-argon"}},
            )
            assert child_resp.status_code == 201
            child_id = int(child_resp.json()["id"])
            assert _harness(db_conn, child_id) == "antigravity"

        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT config_overlay, birth_config FROM agents_meta WHERE id = %s", (child_id,)
            )
            row = cur.fetchone()
        assert row is not None
        assert row[0]["llm_model"] == "gemini-4-argon"
        assert row[1]["reasoning_effort"] == "high"

    def test_agent_spawner_cross_harness_requires_model(self, db_conn: psycopg.Connection) -> None:
        with gateway_test_client() as client:
            _seed_harnesses(client)
            parent = _spawn(
                client,
                {
                    "config": {
                        "harness": "antigravity",
                        "llm_model": "gemini-4-argon",
                        "reasoning_effort": "high",
                    },
                },
            )
            child_resp = spawn_via_http(
                client,
                {"spawner": f"agent:{parent}", "config": {"harness": "codex"}},
            )
            assert child_resp.status_code == 422
            assert "model-and-provider-policy" in child_resp.text
