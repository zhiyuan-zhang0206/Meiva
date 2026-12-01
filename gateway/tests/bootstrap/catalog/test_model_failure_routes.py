from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest

from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.packages.tests.lm.providers.provider_plugin_support import (
    provider_plugin as provider_plugin,
)
from base.paths import plugins_dir
from gateway.tests.auth.gateway_config import GatewayTestClient, gateway_test_client, spawn_via_http
from gateway.tests.support.runner_ops.ops_stub import RunnerOps


@pytest.fixture
def failed_provider_agent(
    provider_plugin: Callable[..., None],
    gateway_local_runner: RunnerOps,
    unit_home: Path,
    *,
    machine_identity: MachineIdentityReader,
) -> Iterator[tuple[GatewayTestClient, int]]:
    with gateway_test_client(machine=machine_identity) as client:
        born = spawn_via_http(
            client,
            {
                "prompt": "keep this agent",
                "prompt_source": "user",
                "config": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
            },
        )
        assert born.status_code == 201, born.text
        agent_id = born.json()["id"]
    provider_plugin(dir_name="z_broken_provider")
    (plugins_dir(home=unit_home) / "z_broken_provider" / "provider.py").write_text(
        'raise RuntimeError("provider private diagnostic")\n'
    )
    with gateway_test_client(machine=machine_identity) as client:
        yield client, agent_id


def test_unavailable_model_cannot_change_defaults_or_spawn(
    failed_provider_agent: tuple[GatewayTestClient, int], db_conn: psycopg.Connection
) -> None:
    client, _agent_id = failed_provider_agent
    before = db_conn.execute("SELECT count(*) FROM agents").fetchone()
    spawn = spawn_via_http(
        client,
        {
            "prompt": "blocked",
            "prompt_source": "user",
            "config": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
        },
    )
    assert spawn.status_code == 503, spawn.text
    assert db_conn.execute("SELECT count(*) FROM agents").fetchone() == before


def test_text_delivery_and_history_survive_provider_failure(
    failed_provider_agent: tuple[GatewayTestClient, int],
) -> None:
    client, agent_id = failed_provider_agent
    text = client.post(
        f"/api/agents/{agent_id}/messages",
        json={"content": "still reachable", "source": "user"},
    )
    assert text.status_code == 201, text.text
    assert client.get(f"/api/agents/{agent_id}/messages").status_code == 200


@pytest.mark.usefixtures("gateway_local_runner")
def test_normal_birth_pin_keeps_list_and_detail_capabilities_consistent(
    db_conn: psycopg.Connection,
    cluster_defaults_unset: None,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    with gateway_test_client(machine=machine_identity) as client:
        born = spawn_via_http(
            client,
            {
                "prompt": "retain the birth model",
                "prompt_source": "user",
                "config": {"llm_model": "claude-sonnet-5", "reasoning_effort": "high"},
            },
        )
        assert born.status_code == 201, born.text
        agent_id = born.json()["id"]
        pins = db_conn.execute(
            "SELECT config_overlay ->> 'llm_model', birth_config ->> 'llm_model' FROM agents_meta WHERE id=%s",
            (agent_id,),
        ).fetchone()
        assert pins == ("claude-sonnet-5", None)
        detail = client.get(f"/api/agents/{agent_id}")
        assert detail.status_code == 200 and detail.json()["supports_vision"] is True
        for path in ("/api/agents", "/api/agents/roster"):
            response = client.get(path)
            assert response.status_code == 200, response.text
            assert response.json()["agents"][0]["supports_vision"] is True

        child = spawn_via_http(
            client,
            {
                "prompt": "inherit parent model",
                "prompt_source": "user",
                "spawner": f"agent:{agent_id}",
            },
        )
        assert child.status_code == 201, child.text
        child_id = child.json()["id"]
        child_pins = db_conn.execute(
            "SELECT config_overlay ->> 'llm_model', birth_config ->> 'llm_model' FROM agents_meta WHERE id=%s",
            (child_id,),
        ).fetchone()
        assert child_pins == (None, "claude-sonnet-5")
        child_detail = client.get(f"/api/agents/{child_id}")
        assert child_detail.status_code == 200 and child_detail.json()["supports_vision"] is True


def test_existing_agent_projection_survives_provider_failure(
    failed_provider_agent: tuple[GatewayTestClient, int],
) -> None:
    client, agent_id = failed_provider_agent
    for path in ("/api/agents", "/api/agents/roster"):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)
        assert [card["agent_id"] for card in response.json()["agents"]] == [agent_id]
        assert response.json()["agents"][0]["supports_vision"] is None
    detail = client.get(f"/api/agents/{agent_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["supports_vision"] is None
    assert detail.json()["status"] == "idling"
    dashboard = client.get("/api/stats/dashboard")
    assert dashboard.status_code == 200, dashboard.text
    assert dashboard.json()["working_count"] == 0
    assert dashboard.json()["openai_cost_usd"] is None
    assert dashboard.json()["anthropic_cost_usd"] is None
    assert dashboard.json()["google_cost_usd"] is None


def test_model_requests_report_unavailable(
    failed_provider_agent: tuple[GatewayTestClient, int],
) -> None:
    client, agent_id = failed_provider_agent
    for path in (
        "/api/models",
        "/api/config/resolved",
        f"/api/agents/{agent_id}/token-usage",
        f"/api/agents/{agent_id}/context-breakdown",
    ):
        response = client.get(path)
        assert response.status_code == 503, (path, response.text)
        assert response.json()["code"] == "model_catalog_unavailable"
    for path, body in (
        ("/api/memory/search", {"query": "recover the provider", "purpose": "search"}),
        (
            f"/api/agents/{agent_id}/restart",
            {
                "message": "recover the provider",
                "config_overlay": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
            },
        ),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 503, (path, response.text)
        assert response.json()["code"] == "model_catalog_unavailable"
