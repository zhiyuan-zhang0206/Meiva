# meiva:note
# Force cancellation follows commit; failed launch validation preserves birth state.

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from base.cluster.machine import MachineIdentityReader
from base.config import settings
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from base.lm.harness.registration import HarnessRegistration, RegistrationStore
from base.paths import harness_registrations_dir
from ops import lifecycle
from ops.lifecycle.hosted_turn import (
    LocalAgentHost,
    TransferSourceDrainError,
    drain_transfer_source,
)
from ops.lifecycle.tests.loopback.agent_host import serve_agent_host
from ops.lifecycle.tests.loopback.scripted_post import Reply, closed_port, serve_post
from ops.rpc_schemas import LaunchAgentRequest, TerminateAgentRequest


# meiva:note
# The agent host is asked to cancel the turn only after the termination is committed: its cancel
# route reads the agent row over its own connection, the way the host's turn would see it.
async def test_force_terminate_hosted_commits_before_cancelling_turn(
    lifecycle_agent_id: int,
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    database: Database,
    event_bus: EventBus,
    unit_home: Path,
) -> None:
    statuses_seen_by_the_host: list[tuple[object, ...] | None] = []

    def host_reads_the_row(agent_id: int) -> None:
        with psycopg.connect(settings.data_plane.db_url) as probe:
            statuses_seen_by_the_host.append(
                probe.execute("SELECT status FROM agents_meta WHERE id=%s", (agent_id,)).fetchone()
            )

    with serve_agent_host(unit_home, on_cancel=host_reads_the_row) as served:
        resp = await lifecycle.terminate_agent_op(
            database,
            event_bus,
            lifecycle_agent_id,
            TerminateAgentRequest(force=True),
            db_pool,
            host=served.host,
        )
    assert resp.status == "enqueued"
    # meiva:note
    # No PTY service is running in this boundary test. The durable cutoff is recorded, while
    # cleanup stays unconfirmed instead of being reported as a successful empty kill.
    assert resp.shell_sessions is None
    assert served.cancel_requests == [lifecycle_agent_id]
    assert statuses_seen_by_the_host == [("terminated",)]
    assert db_conn.execute(
        "SELECT kind, status FROM inbound_messages WHERE agent_id=%s", (lifecycle_agent_id,)
    ).fetchall() == [("terminate", "done")]


# meiva:note
# The cancel call is a best-effort accelerator: a host that cannot be reached leaves the committed
# force termination and its response unchanged.
async def test_force_terminate_survives_an_unreachable_agent_host(
    lifecycle_agent_id: int,
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    database: Database,
    event_bus: EventBus,
    unit_home: Path,
) -> None:
    host = LocalAgentHost(home=unit_home, health_port=closed_port())

    resp = await lifecycle.terminate_agent_op(
        database,
        event_bus,
        lifecycle_agent_id,
        TerminateAgentRequest(force=True),
        db_pool,
        host=host,
    )

    assert resp.status == "enqueued"
    assert db_conn.execute(
        "SELECT status FROM agents_meta WHERE id=%s", (lifecycle_agent_id,)
    ).fetchone() == ("terminated",)


@pytest.mark.asyncio
async def test_launch_agent_op_hosted_validation_failure_preserves_its_row(
    lifecycle_agent_id: int,
    db_conn: psycopg.Connection,
    db_pool: ConnectionPool,
    database: Database,
    event_bus: EventBus,
    machine_identity: MachineIdentityReader,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
) -> None:
    attempt_id = uuid4()
    db_conn.execute(
        "UPDATE agents_meta SET last_launch_attempt_id=%s WHERE id=%s",
        (attempt_id, lifecycle_agent_id),
    )
    before = db_conn.execute(
        "SELECT status, birth_config, termination_source FROM agents_meta WHERE id=%s",
        (lifecycle_agent_id,),
    ).fetchone()
    db_conn.commit()
    assert before is not None
    body = LaunchAgentRequest(
        agent_id=lifecycle_agent_id,
        launch_attempt_id=attempt_id,
        birth_config=before[1],
        config={"llm_model": "not-a-registered-launch-model"},
    )
    with pytest.raises(ValueError, match="not-a-registered-launch-model"):
        await lifecycle.launch_agent_op(
            database,
            event_bus,
            body,
            db_pool,
            catalog=model_catalog,
            authority=config_authority,
            local_machine=machine_identity.name(),
            environ=os.environ,
        )
    assert (
        db_conn.execute(
            "SELECT status, birth_config, termination_source FROM agents_meta WHERE id=%s",
            (lifecycle_agent_id,),
        ).fetchone()
        == before
    )
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (lifecycle_agent_id,)
    ).fetchone() == (0,)


_ROUTE = "/drain-transfer-source"
_TRANSFER_ID = "aa" * 16


async def test_offline_source_requires_no_live_provider_registration(tmp_path: Path) -> None:
    pidfile = tmp_path / "agent-host.pid"
    host = LocalAgentHost(home=tmp_path, health_port=closed_port())
    await drain_transfer_source(7, transfer_id=_TRANSFER_ID, host=host, pidfile=pidfile)
    store = RegistrationStore(harness_registrations_dir(home=tmp_path))
    store.write(
        HarnessRegistration(
            agent_id=7,
            harness="codex",
            external_session_id="session-7",
            machine="source",
            controller_pid=os.getpid(),
            handle_sha256="0" * 64,
            created_at="2026-11-08T00:00:00+00:00",
            expires_at="2026-11-08T01:00:00+00:00",
        )
    )
    with pytest.raises(TransferSourceDrainError, match="live or invalid registration"):
        await drain_transfer_source(7, transfer_id=_TRANSFER_ID, host=host, pidfile=pidfile)


@pytest.mark.parametrize("matching", [True, False])
async def test_source_receipt_is_scoped_to_pid_and_home(tmp_path: Path, matching: bool) -> None:
    pid = os.getpid()
    pidfile = tmp_path / "agent-host.pid"
    _ = pidfile.write_text(str(pid), encoding="ascii")

    def handler(body: dict[str, object]) -> Reply:
        assert body == {
            "agent_id": 7,
            "pid": pid,
            "home": str(tmp_path),
            "transfer_id": _TRANSFER_ID,
        }
        home = tmp_path if matching else tmp_path / "foreign"
        return Reply({"drained": True, "pid": pid, "home": str(home), "transfer_id": _TRANSFER_ID})

    with serve_post({_ROUTE: handler}) as peer:
        host = LocalAgentHost(home=tmp_path, health_port=peer.port)
        if matching:
            await drain_transfer_source(7, transfer_id=_TRANSFER_ID, host=host, pidfile=pidfile)
        else:
            with pytest.raises(TransferSourceDrainError, match="without a matching drain receipt"):
                await drain_transfer_source(7, transfer_id=_TRANSFER_ID, host=host, pidfile=pidfile)


async def test_live_pid_with_unreachable_host_fails_closed(tmp_path: Path) -> None:
    pidfile = tmp_path / "agent-host.pid"
    _ = pidfile.write_text(str(os.getpid()), encoding="ascii")
    host = LocalAgentHost(home=tmp_path, health_port=closed_port())
    with pytest.raises(TransferSourceDrainError, match="cannot verify source writer drain"):
        await drain_transfer_source(7, transfer_id=_TRANSFER_ID, host=host, pidfile=pidfile)
