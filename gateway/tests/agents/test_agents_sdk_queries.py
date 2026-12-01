"""Gateway integration for SDK directory queries and spawn configuration."""

from __future__ import annotations

from typing import Any

import httpx
import psycopg
import pytest

import meiva
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db.code_version_gate import ProcessDbGate
from gateway.tests.agents.sdk_support import (
    gateway_wire,
    spawn_agent,
)
from gateway.tests.agents.sdk_support import sdk_via_gateway as sdk_via_gateway
from gateway.tests.agents.sdk_support import self_agent as self_agent
from meiva import gateway_client
from meiva.agents import AgentNotFound, AgentStatus
from meiva.gateway_client import use_client


class TestListAgents:
    def test_gateway_client_reads_exactly_one_page(self) -> None:
        calls: list[httpx.Request] = []
        page: dict[str, object] = {"agents": [], "next_cursor": 17}

        def answer(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json=page)

        with (
            httpx.Client(base_url="http://gateway", transport=httpx.MockTransport(answer)) as http,
            use_client(http),
        ):
            assert (
                gateway_client.list_agents(
                    display_to_user=False, query="research", before_id=42, limit=5
                )
                == page
            )
        [request] = calls
        assert (request.method, request.url.path) == ("GET", "/api/agents")
        assert dict(request.url.params) == {
            "display_to_user": "false",
            "query": "research",
            "before_id": "42",
            "limit": "5",
        }

    def test_unfiltered_directory_includes_legacy_rows_as_idling(
        self,
        db_conn: psycopg.Connection,
        *,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        ids = [
            spawn_agent(
                config_authority=config_authority,
                database_gate=database_gate,
                local_machine=machine_identity,
            )
            for _ in range(3)
        ]
        for agent_id, status in zip(ids, ("running", "idling", "terminated"), strict=True):
            db_conn.execute("UPDATE agents_meta SET status = %s WHERE id = %s", (status, agent_id))
        db_conn.commit()

        page = meiva.agents.list_agents()
        assert isinstance(page, meiva.agents.AgentDirectoryPage)
        assert [row.agent_id for row in page.agents] == list(reversed(ids))
        assert [row.status for row in page.agents] == [
            AgentStatus.IDLING,
            AgentStatus.IDLING,
            AgentStatus.RUNNING,
        ]
        assert page.next_cursor is None

    def test_empty_page_has_no_cursor(self, db_conn: psycopg.Connection) -> None:
        page = meiva.agents.list_agents()
        assert page.agents == []
        assert page.next_cursor is None

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"limit": 0},
            {"limit": 201},
            {"before_id": 0},
            {"query": "x" * 201},
        ],
    )
    def test_invalid_page_arguments_fail_before_reading(self, kwargs: dict[str, Any]) -> None:
        with gateway_wire() as requests, pytest.raises(ValueError):
            meiva.agents.list_agents(**kwargs)
        assert requests == []

    def test_get_status_uses_direct_detail_not_directory(self) -> None:
        calls: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"status": "terminated"})

        with (
            httpx.Client(base_url="http://gateway", transport=httpx.MockTransport(answer)) as http,
            use_client(http),
        ):
            assert meiva.agents.get_status(1) == AgentStatus.IDLING
        [request] = calls
        assert (request.method, request.url.path) == ("GET", "/api/agents/1")

    def test_get_status_for_missing_agent_raises(self, db_conn: psycopg.Connection) -> None:
        with pytest.raises(AgentNotFound):
            meiva.agents.get_status(999999)

    @pytest.mark.parametrize("forked", [False, True])
    def test_directory_row_preserves_fork_source(
        self, db_conn: psycopg.Connection, self_agent: int, forked: bool
    ) -> None:
        agent_id = meiva.agents.spawn()
        db_conn.execute(
            "UPDATE agents_meta SET fork_source_agent_id = %s, "
            "fork_source_checkpoint_id = %s WHERE id = %s",
            (self_agent if forked else None, "ck" if forked else None, agent_id),
        )
        db_conn.commit()

        page = meiva.agents.list_agents(query=str(agent_id))

        [row] = page.agents
        assert row.agent_id == agent_id
        assert row.fork_source_agent_id == (self_agent if forked else None)
        assert row.spawner == f"agent:{self_agent}"

    def test_agent_row_keeps_domain_fields(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        agent_id = meiva.agents.spawn()
        db_conn.execute("UPDATE agents SET label = 'test-agent' WHERE id = %s", (agent_id,))
        db_conn.execute("UPDATE agents_meta SET status = 'running' WHERE id = %s", (agent_id,))
        db_conn.commit()

        page = meiva.agents.list_agents(query=str(agent_id))
        assert len(page.agents) == 1
        row = page.agents[0]
        assert row.agent_id == agent_id
        assert row.status is AgentStatus.RUNNING
        assert row.spawner == f"agent:{self_agent}"
        assert row.fork_source_agent_id is None
        assert row.label == "test-agent"
        assert row.spawned_at is not None and row.last_active_at is not None
        assert row.machine
        assert f"#{agent_id}" in str(row)
        assert "test-agent" in str(row) and "machine=" in str(row)
        assert "pid=" not in str(row)


class TestSpawnConfig:
    # meiva:note
    # spawn(config_overlay=...) stores the validated overlay on the new agent.
    def test_spawn_passes_validated_config(
        self, db_conn: psycopg.Connection, self_agent: int
    ) -> None:
        agent_id = meiva.agents.spawn(
            config_overlay={"llm_model": "claude-sonnet-5", "reasoning_effort": "high"},
        )

        row = db_conn.execute(
            "SELECT config_overlay FROM agents_meta WHERE id = %s", (agent_id,)
        ).fetchone()
        assert row == ({"llm_model": "claude-sonnet-5", "reasoning_effort": "high"},)

    def test_spawn_rejects_preset_overlay_key(self, self_agent: int) -> None:
        from base.packages.plugins.plugin_errors import InvalidConfigOverlay

        with gateway_wire() as requests, pytest.raises(InvalidConfigOverlay):
            meiva.agents.spawn(
                config_overlay={
                    "preset": "coder",
                    "llm_model": "claude-sonnet-5",
                    "reasoning_effort": "high",
                },
            )
        assert requests == []

    def test_spawn_rejects_non_per_agent_config(self, self_agent: int) -> None:
        """spawn(config_overlay=...) rejects fields not marked per_agent — raises before spawning."""
        from base.packages.plugins.plugin_errors import InvalidConfigOverlay

        with gateway_wire() as requests, pytest.raises(InvalidConfigOverlay):
            meiva.agents.spawn(
                config_overlay={"db_url": "postgres://nope"},
            )
        assert requests == []


class TestLifecycleResultEnums:
    """The gateway response schema uses the shared restart status enum."""

    def test_restart_result_matches_gateway_schema(self) -> None:
        from typing import get_type_hints

        from base.api_contracts.agent_contract import RestartResult
        from ops.rpc_schemas import RestartAgentResponse

        assert get_type_hints(RestartAgentResponse)["status"] is RestartResult
        schema = RestartAgentResponse.model_json_schema()
        reference = schema["properties"]["status"]["$ref"]
        assert reference.startswith("#/$defs/")
        values = schema["$defs"][reference.removeprefix("#/$defs/")]["enum"]
        assert values
        assert {m.value for m in RestartResult} == set(values)
