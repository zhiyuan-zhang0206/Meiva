# meiva:note
# `POST /api/agents/{id}/interrupt` commits its note and message before interrupting; `/compact` queues one request.

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

from base.api_contracts.agent_contract import Harness, HarnessBilling
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import MachineIdentitySetter
from base.sessions.pty import terminal_fence
from gateway.schemas.models import HarnessAvailability, HarnessModelOption
from gateway.tests.auth.gateway_config import GatewayTestClient, gateway_test_client, spawn_via_http
from gateway.tests.support.runner_ops.ops_stub import RunnerOps


def _seed_harnesses(client: GatewayTestClient, machine: str) -> None:
    client.app.state.harness_cache.store(
        machine,
        [
            HarnessAvailability(
                harness=Harness.CLAUDE_CODE,
                status="available",
                reason="signed in",
                launchable=True,
                billing=HarnessBilling.SUBSCRIPTION,
                models=[
                    HarnessModelOption(
                        id="claude-opus-5-5",
                        reasoning_effort_options=["low", "high"],
                        reasoning_effort_default="high",
                    )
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
                        id="gpt-6.1-sol",
                        reasoning_effort_options=["low", "medium", "high"],
                        reasoning_effort_default="medium",
                    )
                ],
            ),
            HarnessAvailability(
                harness=Harness.ANTIGRAVITY,
                status="available",
                reason="signed in",
                launchable=True,
                billing=HarnessBilling.SUBSCRIPTION,
                models=[
                    HarnessModelOption(
                        id="gemini-4-hydrogen",
                        reasoning_effort_options=["low", "high"],
                        reasoning_effort_default="high",
                    )
                ],
            ),
        ],
    )


@pytest.fixture
def _local_machine(
    set_machine_identity: MachineIdentitySetter, gateway_local_runner: RunnerOps
) -> MachineIdentityReader:
    return set_machine_identity(role="agent-runner")


def _set_agent(db_conn: psycopg.Connection, agent_id: int, *, machine: str, status: str) -> None:
    db_conn.execute(
        "UPDATE agents_meta SET machine = %s, status = %s WHERE id = %s",
        (machine, status, agent_id),
    )
    db_conn.commit()


def _inbound(db_conn: psycopg.Connection, agent_id: int) -> list[tuple[str, str, str]]:
    rows = db_conn.execute(
        "SELECT kind, source, content FROM inbound_messages WHERE agent_id = %s ORDER BY id",
        (agent_id,),
    ).fetchall()
    db_conn.commit()
    return rows


def test_interrupt_of_an_unknown_agent_is_404(_local_machine: MachineIdentityReader) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        response = client.post(
            "/api/agents/987654/interrupt", json={"message": "stop", "source": "agent:3"}
        )
    assert response.status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"source": "agent:3"},
        {"source": "agent:3", "message": ""},
        {"source": "agent:3", "message": "   "},
        {"source": "user", "message": "  "},
        {"source": "not-a-source", "message": "stop"},
    ],
)
def test_interrupt_refuses_a_missing_or_blank_message_and_a_bad_source(
    _local_machine: MachineIdentityReader,
    gateway_local_runner: RunnerOps,
    db_conn: psycopg.Connection,
    body: dict[str, str],
) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        agent_id = spawn_via_http(client, {}).json()["id"]
        _set_agent(db_conn, agent_id, machine=gateway_local_runner.name, status="running")
        before = _inbound(db_conn, agent_id)
        response = client.post(f"/api/agents/{agent_id}/interrupt", json=body)
    assert response.status_code == 422
    assert _inbound(db_conn, agent_id) == before


def test_interrupt_of_an_idle_agent_delivers_the_message_and_answers_not_running(
    _local_machine: MachineIdentityReader,
    gateway_local_runner: RunnerOps,
    db_conn: psycopg.Connection,
) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        agent_id = spawn_via_http(client, {}).json()["id"]
        _set_agent(db_conn, agent_id, machine=gateway_local_runner.name, status="idling")
        before = len(_inbound(db_conn, agent_id))
        response = client.post(
            f"/api/agents/{agent_id}/interrupt", json={"message": "hello", "source": "agent:3"}
        )
    assert response.status_code == 200
    assert response.json() == {"status": "not_running"}
    assert _inbound(db_conn, agent_id)[before:] == [("chat", "agent:3", "hello")]


def test_interrupt_of_a_running_external_agent_records_the_real_source_and_the_reason(
    _local_machine: MachineIdentityReader,
    gateway_local_runner: RunnerOps,
    db_conn: psycopg.Connection,
) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        _seed_harnesses(client, gateway_local_runner.name)
        agent_id = spawn_via_http(
            client,
            {
                "config": {
                    "harness": "codex",
                    "llm_model": "gpt-6.1-sol",
                    "reasoning_effort": "medium",
                }
            },
        ).json()["id"]
        _set_agent(db_conn, agent_id, machine=gateway_local_runner.name, status="running")
        before = len(_inbound(db_conn, agent_id))
        response = client.post(
            f"/api/agents/{agent_id}/interrupt", json={"message": "use plan B", "source": "agent:3"}
        )
    assert response.status_code == 200
    assert response.json() == {"status": "interrupted"}
    assert _inbound(db_conn, agent_id)[before:] == [
        (
            "system_note",
            "agent:3",
            "Your running turn was interrupted by agent:3. Their message follows.",
        ),
        ("chat", "agent:3", "use plan B"),
        ("interrupt", "agent:3", ""),
    ]


def test_the_stop_button_needs_no_message_and_leaves_a_note_for_the_agent(
    _local_machine: MachineIdentityReader,
    gateway_local_runner: RunnerOps,
    db_conn: psycopg.Connection,
) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        _seed_harnesses(client, gateway_local_runner.name)
        agent_id = spawn_via_http(
            client,
            {
                "config": {
                    "harness": "codex",
                    "llm_model": "gpt-6.1-sol",
                    "reasoning_effort": "medium",
                }
            },
        ).json()["id"]
        _set_agent(db_conn, agent_id, machine=gateway_local_runner.name, status="running")
        before = len(_inbound(db_conn, agent_id))
        response = client.post(f"/api/agents/{agent_id}/interrupt", json={"source": "user"})
    assert response.status_code == 200
    assert _inbound(db_conn, agent_id)[before:] == [
        ("interrupt", "user", ""),
        ("system_note", "user", "Your running turn was interrupted by user."),
    ]


def test_compact_queues_one_request_for_the_agents_next_turn(
    _local_machine: MachineIdentityReader,
    gateway_local_runner: RunnerOps,
    db_conn: psycopg.Connection,
) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        agent_id = spawn_via_http(client, {}).json()["id"]
        _set_agent(db_conn, agent_id, machine=gateway_local_runner.name, status="idling")
        response = client.post(f"/api/agents/{agent_id}/compact")
    assert response.status_code == 200
    inbound_id = response.json()["inbound_id"]
    assert db_conn.execute(
        "SELECT agent_id,kind,status FROM inbound_messages WHERE id = %s", (inbound_id,)
    ).fetchone() == (agent_id, "compact_request", "pending")


def test_compact_queues_a_request_for_a_hidden_idling_agent(
    _local_machine: MachineIdentityReader,
    gateway_local_runner: RunnerOps,
    db_conn: psycopg.Connection,
) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        agent_id = spawn_via_http(client, {}).json()["id"]
        _set_agent(db_conn, agent_id, machine=gateway_local_runner.name, status="idling")
        db_conn.execute("UPDATE agents_meta SET display_to_user = FALSE WHERE id = %s", (agent_id,))
        db_conn.commit()
        response = client.post(f"/api/agents/{agent_id}/compact")
    assert response.status_code == 200
    assert db_conn.execute(
        "SELECT kind,status FROM inbound_messages WHERE id = %s",
        (response.json()["inbound_id"],),
    ).fetchone() == ("compact_request", "pending")
    assert db_conn.execute(
        "SELECT status FROM agents_meta WHERE id = %s", (agent_id,)
    ).fetchone() == ("idling",)


def test_compact_of_an_unknown_agent_is_404(_local_machine: MachineIdentityReader) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        assert client.post("/api/agents/987654/compact").status_code == 404


def test_compact_refuses_an_external_harness_agent_with_400(
    _local_machine: MachineIdentityReader,
    gateway_local_runner: RunnerOps,
    db_conn: psycopg.Connection,
) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        _seed_harnesses(client, gateway_local_runner.name)
        agent_id = spawn_via_http(
            client,
            {
                "config": {
                    "harness": "claude_code",
                    "llm_model": "claude-opus-5-5",
                    "reasoning_effort": "high",
                }
            },
        ).json()["id"]
        _set_agent(db_conn, agent_id, machine=gateway_local_runner.name, status="idling")
        response = client.post(f"/api/agents/{agent_id}/compact")
    assert response.status_code == 400
    assert (
        response.json()["detail"]
        == "Compaction is not supported for external harness 'claude_code'; the external CLI owns its own context window."
    )
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id = %s AND kind = 'compact_request'",
        (agent_id,),
    ).fetchone() == (0,)


@pytest.mark.parametrize("status", ["running", "idling"])
@pytest.mark.parametrize(
    ("harness", "model"),
    [
        ("claude_code", "claude-opus-5-5"),
        ("codex", "gpt-6.1-sol"),
        ("antigravity", "gemini-4-hydrogen"),
    ],
)
def test_restart_keeps_the_external_harness_and_is_enqueued_in_either_state(
    _local_machine: MachineIdentityReader,
    gateway_local_runner: RunnerOps,
    db_conn: psycopg.Connection,
    unit_home: Path,
    status: str,
    harness: str,
    model: str,
) -> None:
    with gateway_test_client(machine=_local_machine) as client:
        _seed_harnesses(client, gateway_local_runner.name)
        agent_id = spawn_via_http(
            client,
            {"config": {"harness": harness, "llm_model": model, "reasoning_effort": "high"}},
        ).json()["id"]
        _ = db_conn.execute(
            "UPDATE agents_meta SET machine=%s, status=%s, session_index=1 WHERE id=%s",
            (gateway_local_runner.name, status, agent_id),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_shell_ttls (agent_id,session_id,expires_at) "
            "VALUES (%s,0,now() + interval '1 hour')",
            (agent_id,),
        )
        db_conn.commit()
        response = client.post(
            f"/api/agents/{agent_id}/restart", json={"message": "restart in place"}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"status": "enqueued"}
    assert db_conn.execute(
        "SELECT session_id FROM agent_shell_ttls WHERE agent_id=%s", (agent_id,)
    ).fetchall() == [(0,)]
    assert agent_id not in terminal_fence.read(unit_home).cutoffs
