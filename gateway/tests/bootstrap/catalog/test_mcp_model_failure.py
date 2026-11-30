from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest

from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.tests.configuration import snapshot_process_config
from base.packages.tests.lm.providers.provider_plugin_support import (
    provider_plugin as provider_plugin,
)
from base.paths import plugins_dir
from gateway.tests.auth.gateway_config import GatewayTestClient, gateway_test_client, spawn_via_http
from gateway.tests.mcp_calls import post_message, tool_call, tool_result
from gateway.tests.support.runner_ops.ops_stub import RunnerOps


@pytest.fixture
def failed_provider_agent(
    provider_plugin: Callable[..., None],
    gateway_local_runner: RunnerOps,
    unit_home: Path,
    *,
    machine_identity: MachineIdentityReader,
) -> Iterator[tuple[GatewayTestClient, int]]:
    boot = snapshot_process_config()
    boot.set_field("mcp_endpoint_enabled", True)
    with gateway_test_client(machine=machine_identity, boot=boot) as client:
        born = spawn_via_http(client, {"prompt": "retain this agent", "prompt_source": "user"})
        assert born.status_code == 201, born.text
        agent_id = born.json()["id"]

    provider_plugin(dir_name="z_broken_provider")
    (plugins_dir(home=unit_home) / "z_broken_provider" / "provider.py").write_text(
        'raise RuntimeError("provider private diagnostic")\n'
    )
    with gateway_test_client(machine=machine_identity, boot=boot) as client:
        yield client, agent_id


def test_provider_failure_keeps_mcp_reads(
    failed_provider_agent: tuple[GatewayTestClient, int],
) -> None:
    client, agent_id = failed_provider_agent
    tools = post_message(client, {"jsonrpc": "2.0", "id": 0, "method": "tools/list"})
    assert {tool["name"] for tool in tools[0]["result"]["tools"]} == {
        "list_agents",
        "get_agent",
        "cluster_status",
        "spawn_agent_guarded_v1",
        "send_message",
        "get_messages",
    }
    listed = tool_result(tool_call(client, "list_agents", {}))
    assert [card["agent_id"] for card in listed["agents"]] == [agent_id]
    assert listed["agents"][0]["supports_vision"] is None
    detail = tool_result(tool_call(client, "get_agent", {"agent_id": agent_id}))
    assert detail["agent_id"] == agent_id and detail["supports_vision"] is None


def test_provider_failure_blocks_new_model_work(
    failed_provider_agent: tuple[GatewayTestClient, int], db_conn: psycopg.Connection
) -> None:
    client, _agent_id = failed_provider_agent
    result = tool_call(
        client,
        "spawn_agent_guarded_v1",
        {
            "prompt": "new",
            "idempotency_key": "blocked-model",
            "config_overlay": {"llm_model": "deepseek-flash"},
        },
    )
    assert result["result"]["isError"] is True
    assert "Model catalog is unavailable" in tool_result(result)
    assert "provider private diagnostic" not in tool_result(result)
    assert db_conn.execute("SELECT count(*) FROM agents").fetchone() == (1,)


def test_provider_failure_keeps_mcp_recovery_tools(
    failed_provider_agent: tuple[GatewayTestClient, int],
    db_conn: psycopg.Connection,
    *,
    machine_identity: ConfiguredMachineIdentity,
) -> None:
    client, agent_id = failed_provider_agent
    sent = tool_result(
        tool_call(client, "send_message", {"agent_id": agent_id, "content": "still here"})
    )
    assert sent["status"] in {"queued", "claimed", "idling"}
    messages = tool_result(tool_call(client, "get_messages", {"agent_id": agent_id}))
    assert isinstance(messages["messages"], list)
    machine_identity.set(role="gateway")
    status = tool_result(tool_call(client, "cluster_status", {}))
    assert status["machine_name"]
    assert db_conn.execute("SELECT count(*) FROM agents").fetchone() == (1,)
