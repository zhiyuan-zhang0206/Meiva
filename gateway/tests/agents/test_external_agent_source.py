# meiva:note
# Sending as the user versus as a declared external agent, from the CLI to the agent's context.
#
# `user` reaches the agent as an ordinary user message. `external_agent:<subject>[:<instance>]`
# reaches it as a message from that external agent: the agent reads who sent it, and the
# timeline row carries the source so the UI can show the sender. Both pass the same gateway
# credential check; neither declaration grants anything.

from __future__ import annotations

import contextlib
from collections.abc import Generator
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.graph.claim import build_chat_inbound
from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from agent.ownership.tests.ownership_support import admit_owner, agent_row
from agent.runtime.external.harness_inbox import reserve_head_batch
from agent.runtime.external.submission import mark_input_group
from base.agents.context import MeivaContext
from base.agents.messages.envelope import validate_source
from base.agents.messages.harness_input_key import external_wire_input_key
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.idempotency import keyed_headers
from base.clock import SYSTEM_TIMERS, Clock
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.native_process.runtime_incarnation import RuntimeIncarnation
from base.packages.composer_commands import CommandCatalog
from base.paths import meiva_home
from gateway.tests.agents.gateway_auth import without_credentials
from gateway.tests.auth.gateway_config import gateway_test_client

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


_ENVELOPE_INPUTS = TimestampPolicy.from_clock(Clock.from_settings(), timestamps_enabled=False)
_SECRET = "external-agent-source-secret"  # noqa: S105 -- isolated test credential
_EXTERNAL = "external_agent:claude_code:run-7"


# meiva:note
# A real hosted admission: the target is a live agent whose claim path reads the inbound.
async def _admit(
    db: psycopg.Connection, pool: AsyncConnectionPool, database: Database
) -> RuntimeIncarnation:
    agent_id = create_agent(db)
    db.execute(
        "INSERT INTO agents_meta (id, status, machine) VALUES (%s, 'idling', 'host-test') "
        "ON CONFLICT (id) DO UPDATE SET status = 'idling', machine = 'host-test'",
        (agent_id,),
    )
    db.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status) "
        "VALUES (%s, 'Admission fixture', 'chat', 'user', 'claimed')",
        (agent_id,),
    )
    db.commit()
    incarnation = await admit_hosted_runtime(pool, agent_id, "host-test", uuid4(), db=database)
    assert incarnation is not None
    assert await settle_hosted_runtime(
        pool,
        incarnation,
        bus=EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
    )
    db.execute("DELETE FROM inbound_messages WHERE agent_id=%s", (agent_id,))
    db.commit()
    return incarnation


# meiva:note
# Post a message through a real gateway app with the cluster credential on.
@contextlib.contextmanager
def authenticated_gateway(*, machine: MachineIdentityReader) -> Generator[TestClient]:
    with gateway_test_client(machine=machine, cluster_secret=_SECRET) as client:
        yield client


def _send_message(client: TestClient, agent_id: int, content: str, source: str) -> None:
    validate_source(source)
    resp = client.post(
        f"/api/agents/{agent_id}/messages",
        headers={"Authorization": f"Bearer {_SECRET}", **keyed_headers(str(uuid4()))},
        json={"content": content, "source": source},
    )
    assert resp.status_code == 201, resp.text


def _forbidden_gateway() -> httpx.Client:
    raise AssertionError("plain source declarations must not construct an upload client")


async def _claimed_text(
    pool: AsyncConnectionPool, incarnation: RuntimeIncarnation
) -> tuple[str, str, dict[str, object] | None]:
    claimed = await claim_inbound_batch(pool, incarnation.agent_id, incarnation=incarnation)
    assert len(claimed) == 1
    item = claimed[0]
    message = build_chat_inbound(
        item,
        envelope_inputs=_ENVELOPE_INPUTS,
        expand_command=CommandCatalog.system(skills=list, home=meiva_home()).expand,
        gateway=_forbidden_gateway,
        picked_up_at=_PICKED_UP_AT,
    )
    content = message.model_dump()["content"]
    assert isinstance(content, str)
    return item.source, content, item.payload


async def test_cli_send_as_user_reaches_the_agent_as_a_plain_user_message(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    incarnation = await _admit(db_conn, aops_pool, database)
    with authenticated_gateway(machine=machine_identity) as client:
        _send_message(client, incarnation.agent_id, "run the checks", "user")
    source, content, payload = await _claimed_text(aops_pool, incarnation)
    assert source == "user"
    assert payload is None
    assert content == "run the checks"


async def test_cli_send_as_external_agent_reaches_the_agent_as_that_agent(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    incarnation = await _admit(db_conn, aops_pool, database)
    with authenticated_gateway(machine=machine_identity) as client:
        _send_message(client, incarnation.agent_id, "I finished the refactor", _EXTERNAL)
    source, content, payload = await _claimed_text(aops_pool, incarnation)
    assert source == _EXTERNAL
    assert payload == {
        "caller_identity": {"kind": "external_agent", "subject": "claude_code", "instance": "run-7"}
    }
    assert content == (
        "External agent (claude_code / run-7; asserted provenance):\n\nI finished the refactor"
    )


async def test_same_key_replay_after_native_claim_preserves_the_original_input(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    incarnation = await _admit(db_conn, aops_pool, database)
    assert incarnation.write_lease is not None
    path = f"/api/agents/{incarnation.agent_id}/messages"
    headers = {"Authorization": f"Bearer {_SECRET}", **keyed_headers(str(uuid4()))}
    request = {"content": "Keep the original input", "source": _EXTERNAL}

    with authenticated_gateway(machine=machine_identity) as client:
        first = client.post(path, headers=headers, json=request)
        assert first.status_code == 201, first.text
        await _claimed_text(aops_pool, incarnation)

        replay = client.post(path, headers=headers, json=request)
        assert replay.status_code == 201, replay.text
        assert replay.json()["inbound_id"] == first.json()["inbound_id"]
        assert replay.json()["duplicate"] is True

        conflict = client.post(path, headers=headers, json={**request, "content": "different"})
        assert conflict.status_code == 409, conflict.text


async def test_a_system_sourced_chat_reaches_the_agent_as_a_system_note(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    # meiva:note
    # The upload delivery writes its file list as `system:upload`. The agent reads it enclosed
    # in the system-note tags — framework machinery, not the human speaking — and it is still a
    # chat inbound the claim delivers.
    # meiva:link agent/messages/docs/message-format.md
    incarnation = await _admit(db_conn, aops_pool, database)
    notice = "Uploaded files on m:\n- a.png: /tmp/a.png"
    with authenticated_gateway(machine=machine_identity) as client:
        _send_message(client, incarnation.agent_id, notice, "system:upload")
    source, content, _ = await _claimed_text(aops_pool, incarnation)
    assert source == "system:upload"
    assert content == f"<system_note>\n{notice}\n</system_note>"


# meiva:note
# The UI shows the sender from the inbound's `source`, so the row must carry it.
async def test_external_agent_message_is_listed_with_its_source_for_the_timeline(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    incarnation = await _admit(db_conn, aops_pool, database)
    with authenticated_gateway(machine=machine_identity) as client:
        _send_message(client, incarnation.agent_id, "hello", _EXTERNAL)
    row = db_conn.execute(
        "SELECT source, kind, source_verified_by, source_transport FROM inbound_messages "
        "WHERE agent_id = %s",
        (incarnation.agent_id,),
    ).fetchone()
    assert row == ("external_agent:claude_code:run-7", "chat", "cluster_bearer", "http")


@pytest.mark.parametrize(
    "source",
    [
        "claude_code",
        "external_agent:",
        "external_agent:a:b:c",
        "external_agent:bad name",
        "unknown:legacy",
    ],
)
def test_gateway_rejects_a_malformed_declaration_before_any_insert(
    db_conn: psycopg.Connection,
    source: str,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    agent_id = create_agent(db_conn)
    db_conn.execute(
        "INSERT INTO agents_meta (id, status) VALUES (%s, 'idling')",
        (agent_id,),
    )
    db_conn.commit()
    with authenticated_gateway(machine=machine_identity) as client:
        response = client.post(
            f"/api/agents/{agent_id}/messages",
            headers={"Authorization": f"Bearer {_SECRET}"},
            json={"content": "hello", "source": source},
        )
    assert response.status_code == 422, response.text
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id = %s", (agent_id,)
    ).fetchone() == (0,)


# meiva:note
# Declaring an identity is not a credential: the gateway check still applies.
async def test_an_unauthenticated_external_agent_declaration_is_refused(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    incarnation = await _admit(db_conn, aops_pool, database)
    with authenticated_gateway(machine=machine_identity) as client:
        response = without_credentials(client).post(
            f"/api/agents/{incarnation.agent_id}/messages",
            json={"content": "hello", "source": _EXTERNAL},
        )
    assert response.status_code == 401


@pytest.mark.parametrize("surface", ["system-note", "messages"])
async def test_inbound_replays_after_external_submission_binding(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    surface: str,
) -> None:
    agent = agent_row(db_conn)
    db_conn.execute("UPDATE agents_meta SET harness='antigravity' WHERE id=%s", (agent,))
    db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by,started_at) "
        "VALUES (%s,1,'antigravity','birth',now())",
        (agent,),
    )
    db_conn.commit()
    owner = await admit_owner(aops_pool, agent, database_gate)
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner)
    path = f"/api/agents/{agent}/{surface}"
    body: dict[str, object] = {"source": _EXTERNAL, "content": "An inbound"}
    if surface == "system-note":
        body.update(note_tag="context", wake=True)
        changed_body = {**body, "wake": False}
    else:
        changed_body = {**body, "content": "Changed content"}
    headers = keyed_headers("inbound-with-runtime-binding")

    with gateway_test_client() as client:
        sent = client.post(path, json=body, headers=headers)
        assert sent.status_code == 201, sent.text
        inbound_id = sent.json()["inbound_id"]
        (row,) = await reserve_head_batch(ctx, agent, direct=True)
        assert row.id == inbound_id
        key = external_wire_input_key(row.id, row.payload)
        assert await mark_input_group(ctx, agent, [row.id], key, direct=True) is not None
        replay = client.post(path, json=body, headers=headers)
        changed = client.post(path, json=changed_body, headers=headers)
        if surface == "messages":
            reconciled = client.post(f"{path}/reconcile", json=body, headers=headers)
            assert reconciled.status_code == 200, reconciled.text
            assert reconciled.json()["inbound_id"] == inbound_id
    assert replay.status_code == 201, replay.text
    assert replay.json()["inbound_id"] == inbound_id
    assert changed.status_code == 409
    assert db_conn.execute(
        "SELECT id, payload->>'harness_input_key' FROM inbound_messages WHERE agent_id=%s",
        (agent,),
    ).fetchall() == [(inbound_id, key)]
