# meiva:note
# End-to-end integration tests for `POST /api/agents/{agent_id}/transfer` across two real
# `local_runner` `agent-ops` daemons and `pty-sessions` daemons with isolated homes, real Postgres,
# and a dialable loopback gateway bundle endpoint. Zero monkeypatching.
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import contextlib
import json
import os
import shlex
import signal
import sys
import tempfile
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psutil
import psycopg
import pytest
from psycopg.types.json import Jsonb

from base import paths
from base.agents.model import birth_config
from base.api_contracts.agent_contract import Harness, HarnessBilling
from base.cluster.machine import MachineFacts
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.db.tests.identity_rows import create_agent
from base.host.system.tests.fake_commands import fake_host
from base.lm.catalog import ModelCatalog
from base.paths import run_dir
from base.sessions.pty import client as pty_client
from base.sessions.pty import terminal_fence
from base.sessions.pty.client import PtyClientConfig
from base.sessions.pty.paths import service_socket_path
from base.sessions.pty.tests.legacy_service import legacy_fence_proxy
from base.sessions.pty.tests.pty_service import DelayedNewProxy, PtyServiceProcess
from base.sessions.tests.poll_until import poll_until
from gateway.cluster.process_boot import LOADED_IMAGE
from gateway.schemas.models import HarnessAvailability, HarnessModelOption
from gateway.tests.auth.gateway_config import (
    GatewayTestClient,
    gateway_test_client,
    gateway_test_config,
)
from gateway.tests.support.runner_ops.local_runner import local_runner
from gateway.tests.support.runner_ops.ops_stub import RunnerOps
from gateway.tests.upload_delivery.support import serving_gateway
from ops.agent_transfer.budget import (
    WORKSPACE_TRANSFER_BYTES_SETTING,
    WORKSPACE_TRANSFER_FILES_SETTING,
)
from ops.agent_transfer.limits import workspace_transfer_limits_from_read_model

_WORKSPACE_WRITER = Path(__file__).with_name("child_workspace_writer.py")


@dataclass(frozen=True)
class TwoRunnerCluster:
    client: GatewayTestClient
    home_a: Path
    home_b: Path
    source_pty: PtyServiceProcess
    runner_a: RunnerOps
    runner_b: RunnerOps


@pytest.fixture
def two_runners(
    db_conn: psycopg.Connection,
    database: Database,
    config_authority: ConfigAuthority,
    model_catalog: ModelCatalog,
    expanded_transfer_schema: None,
) -> Generator[TwoRunnerCluster]:
    temp_root = tempfile.TemporaryDirectory(prefix="pty-")
    root = Path(temp_root.name)
    home_a = root / "a" / "home"
    home_b = root / "runner-b" / "home"
    home_a.mkdir(parents=True)
    home_b.mkdir(parents=True)
    pty_services: list[PtyServiceProcess] = []

    machine_a = MachineFacts.of(
        name="runner-a",
        role=frozenset({"agent-runner"}),
        host="127.0.0.1",
        description="Source runner",
    )
    machine_b = MachineFacts.of(
        name="runner-b",
        role=frozenset({"agent-runner"}),
        host="127.0.0.1",
        description="Target runner",
    )

    try:
        for home in (home_a, home_b):
            assert len(str(service_socket_path(run_dir(home)))) < 90
            service = PtyServiceProcess(home)
            service.start()
            pty_services.append(service)
        with (
            gateway_test_client(
                config=gateway_test_config(upload_recovery_enabled=False),
                raise_server_exceptions=False,
            ) as client,
            serving_gateway(client, client.app.state.db_pool) as loopback_gateway_url,
        ):
            access = replace(client.app.state.gateway_access, gateway_url=loopback_gateway_url)
            client.app.state.gateway_access = access
            with (
                local_runner(
                    db_conn,
                    database=database,
                    authority=config_authority,
                    catalog=model_catalog,
                    machine=machine_a,
                    host=fake_host(),
                    image=LOADED_IMAGE,
                    unit_home=home_a,
                    gateway_access=access,
                ) as runner_a,
                local_runner(
                    db_conn,
                    database=database,
                    authority=config_authority,
                    catalog=model_catalog,
                    machine=machine_b,
                    host=fake_host(),
                    image=LOADED_IMAGE,
                    unit_home=home_b,
                    gateway_access=access,
                ) as runner_b,
            ):
                yield TwoRunnerCluster(
                    client=client,
                    home_a=home_a,
                    home_b=home_b,
                    source_pty=pty_services[0],
                    runner_a=runner_a,
                    runner_b=runner_b,
                )
    finally:
        for service in reversed(pty_services):
            service.stop()
            service_socket_path(run_dir(service.home)).unlink(missing_ok=True)
        temp_root.cleanup()


def seed_transfer_agent(
    conn: psycopg.Connection,
    *,
    machine: str = "runner-a",
    status: str = "idling",
    harness: str = "meiva",
    with_settled_incarnation: bool = True,
) -> int:
    agent_id = create_agent(conn)
    owner = uuid.uuid4() if with_settled_incarnation else None
    gen = uuid.uuid4() if with_settled_incarnation else None
    admitted_at = datetime(2026, 11, 1, 1, 0, tzinfo=UTC) if with_settled_incarnation else None
    conn.execute(
        "INSERT INTO agents_meta (id, status, machine, harness, runtime_owner, runtime_generation, "
        "last_admission_at, session_index) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, 2) "
        "ON CONFLICT (id) DO UPDATE SET "
        "status = EXCLUDED.status, machine = EXCLUDED.machine, harness = EXCLUDED.harness, "
        "runtime_owner = EXCLUDED.runtime_owner, runtime_generation = EXCLUDED.runtime_generation, "
        "last_admission_at = EXCLUDED.last_admission_at, session_index = EXCLUDED.session_index",
        (agent_id, status, machine, harness, owner, gen, admitted_at),
    )
    conn.commit()
    return agent_id


def _assert_transferred_meta_and_cleanup(db_conn: psycopg.Connection, agent_id: int) -> None:
    meta_row = db_conn.execute(
        "SELECT machine, status, runtime_owner, runtime_generation FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone()
    assert meta_row == ("runner-b", "idling", None, None)

    shell_ttls = db_conn.execute(
        "SELECT count(*) FROM agent_shell_ttls WHERE agent_id = %s",
        (agent_id,),
    ).fetchone()
    assert shell_ttls == (0,)


def _assert_transferred_db_records(
    db_conn: psycopg.Connection, agent_id: int, *, message: str | None = None
) -> None:
    _assert_transferred_meta_and_cleanup(db_conn, agent_id)
    inbounds = db_conn.execute(
        "SELECT kind, source, content FROM inbound_messages WHERE agent_id = %s ORDER BY id ASC",
        (agent_id,),
    ).fetchall()
    kinds = [row[0] for row in inbounds]
    assert kinds == ["chat"]
    chat_inbound = [row for row in inbounds if row[0] == "chat"][-1]
    assert chat_inbound[1] == "user"
    assert "Cross-machine transfer from 'runner-a' to 'runner-b'" in chat_inbound[2]
    if message:
        assert message in chat_inbound[2]

    audit = db_conn.execute(
        "SELECT event_name, source, attributes FROM audit_events "
        "WHERE agent_id = %s AND event_name = 'transfer'",
        (agent_id,),
    ).fetchone()
    assert audit is not None and (audit[0], audit[1]) == ("transfer", "user")
    assert (
        audit[2]["from_machine"],
        audit[2]["to_machine"],
    ) == ("runner-a", "runner-b")


def _assert_terminal_fence(home: Path, agent_id: int, cutoff: int) -> None:
    fence = terminal_fence.read(home)
    assert fence.error is None
    assert fence.cutoffs[agent_id] == cutoff


def _start_workspace_writer(cluster: TwoRunnerCluster, agent_id: int) -> tuple[Path, int]:
    workspace = paths.workspace_path(cluster.home_a, agent_id)
    workspace.mkdir(parents=True)
    counter = workspace / "live-writes"
    pidfile = cluster.home_a / "transfer-writer.pid"
    command = shlex.join([sys.executable, "-u", str(_WORKSPACE_WRITER), str(counter), str(pidfile)])
    socket_path = service_socket_path(run_dir(cluster.home_a))
    assert pty_client.create_session(
        f"meiva-agent-{agent_id}-shell-0-transfer-writer",
        str(workspace),
        {},
        command,
        config=PtyClientConfig(connect_wait_s=0.2, socket_path=socket_path),
    )
    poll_until(
        lambda: (pidfile.exists() and counter.exists(), {"pid": pidfile, "counter": counter}),
        what="the workspace-writing PTY payload to start",
    )
    pid = int(pidfile.read_text(encoding="utf-8"))
    baseline = int(counter.read_text(encoding="utf-8"))
    poll_until(
        lambda: (int(counter.read_text(encoding="utf-8")) >= baseline + 3, counter.read_text()),
        what="the PTY payload to keep writing",
    )
    return counter, pid


def _kill_process(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(psutil.NoSuchProcess, psutil.TimeoutExpired):
        psutil.Process(pid).wait(timeout=10)


def _assert_source_did_not_cut_over(
    conn: psycopg.Connection, cluster: TwoRunnerCluster, agent_id: int
) -> None:
    meta = conn.execute(
        "SELECT machine, status FROM agents_meta WHERE id = %s", (agent_id,)
    ).fetchone()
    assert meta == ("runner-a", "idling")
    ttls = conn.execute(
        "SELECT session_id FROM agent_shell_ttls WHERE agent_id = %s ORDER BY session_id",
        (agent_id,),
    ).fetchall()
    assert ttls == [(0,)]
    assert paths.workspace_path(cluster.home_a, agent_id).is_dir()
    assert not paths.workspace_path(cluster.home_b, agent_id).exists()


def test_transfer_idling_agent_moves_workspace_and_queues_chat_on_target(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling")

    ws_a = paths.workspace_path(two_runners.home_a, agent_id)
    (ws_a / "reports").mkdir(parents=True)
    (ws_a / "to_user.md").write_text("# Output Owner\nAll green.\n", encoding="utf-8")
    tool = ws_a / "reports" / "collect.sh"
    tool.write_text("#!/bin/sh\necho collected\n", encoding="utf-8")
    tool.chmod(0o700)
    (ws_a / "collect_link").symlink_to("reports/collect.sh")

    db_conn.execute(
        "INSERT INTO agent_shell_ttls (agent_id, session_id, expires_at) "
        "VALUES (%s, 0, now() + interval '1 hour')",
        (agent_id,),
    )
    db_conn.commit()

    resp = two_runners.client.post(
        f"/api/agents/{agent_id}/transfer",
        json={
            "to_machine": "runner-b",
            "source": "user",
            "message": "Relocating Output owner to company-mini",
            "operation_key": "idling-transfer",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (
        body["agent_id"],
        body["from_machine"],
        body["to_machine"],
        body["agent_status"],
        body["files_transferred"],
    ) == (agent_id, "runner-a", "runner-b", "idling", 2)

    ws_b = paths.workspace_path(two_runners.home_b, agent_id)
    assert (ws_b / "to_user.md").read_text(encoding="utf-8") == "# Output Owner\nAll green.\n"
    assert (ws_b / "reports" / "collect.sh").stat().st_mode & 0o777 == 0o700
    assert str((ws_b / "collect_link").readlink()) == "reports/collect.sh"
    assert not ws_a.exists()

    _assert_transferred_db_records(
        db_conn, agent_id, message="Relocating Output owner to company-mini"
    )


def test_transfer_agent_without_workspace_queues_chat_on_target(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling")

    resp = two_runners.client.post(
        f"/api/agents/{agent_id}/transfer",
        json={"to_machine": "runner-b", "operation_key": "transfer-without-workspace"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["agent_status"] == "idling"
    assert resp.json()["files_transferred"] == 0
    assert resp.json()["killed_shell_sessions"] == []

    _assert_terminal_fence(two_runners.home_a, agent_id, 2)

    meta_row = db_conn.execute(
        "SELECT machine, status, runtime_owner FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone()
    assert meta_row == ("runner-b", "idling", None)
    assert paths.workspace_path(two_runners.home_b, agent_id).is_dir()

    inbounds = db_conn.execute(
        "SELECT kind, source, content FROM inbound_messages WHERE agent_id = %s ORDER BY id ASC",
        (agent_id,),
    ).fetchall()
    kinds = [row[0] for row in inbounds]
    assert kinds == ["chat"]
    chat_inbound = [row for row in inbounds if row[0] == "chat"][-1]
    assert "Cross-machine transfer from 'runner-a' to 'runner-b'" in chat_inbound[2]


def test_transfer_fails_closed_when_a_live_pty_outlives_an_unreachable_service(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling")
    counter, writer_pid = _start_workspace_writer(two_runners, agent_id)
    db_conn.execute(
        "INSERT INTO agent_shell_ttls (agent_id, session_id, expires_at) "
        "VALUES (%s, 0, now() + interval '1 hour')",
        (agent_id,),
    )
    db_conn.commit()

    try:
        before_crash = int(counter.read_text(encoding="utf-8"))
        two_runners.source_pty.signal(signal.SIGKILL)
        assert two_runners.source_pty.wait() < 0
        poll_until(
            lambda: (
                int(counter.read_text(encoding="utf-8")) >= before_crash + 3,
                counter.read_text(),
            ),
            what="the payload to outlive the crashed PTY service",
        )

        before_export = int(counter.read_text(encoding="utf-8"))
        response = two_runners.client.post(
            f"/api/agents/{agent_id}/transfer",
            json={"to_machine": "runner-b", "operation_key": "pty-down"},
        )

        assert response.status_code == 503, response.text
        assert "ServiceDownError" in response.text
        poll_until(
            lambda: (
                int(counter.read_text(encoding="utf-8")) >= before_export + 3,
                counter.read_text(),
            ),
            what="the live payload to keep writing after export was refused",
        )
        _assert_terminal_fence(two_runners.home_a, agent_id, 2)
        _assert_source_did_not_cut_over(db_conn, two_runners, agent_id)
    finally:
        _kill_process(writer_pid)


def test_transfer_refuses_running_agents(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    running_id = seed_transfer_agent(db_conn, machine="runner-a", status="running")
    ws_running = paths.workspace_path(two_runners.home_a, running_id)
    ws_running.mkdir(parents=True)
    (ws_running / "keep.txt").write_text("still running", encoding="utf-8")

    r_run = two_runners.client.post(
        f"/api/agents/{running_id}/transfer",
        json={"to_machine": "runner-b", "operation_key": "running-transfer"},
    )
    assert r_run.status_code == 409
    assert "currently running" in r_run.json()["detail"]
    assert (ws_running / "keep.txt").read_text(encoding="utf-8") == "still running"
    assert not paths.workspace_path(two_runners.home_b, running_id).exists()


def test_transfer_reports_an_external_session_whose_transcript_cannot_move(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    two_runners.client.app.state.harness_cache.store(
        "runner-b",
        [
            HarnessAvailability(
                harness=Harness.CODEX,
                status="available",
                reason="test destination probe",
                launchable=True,
                billing=HarnessBilling.SUBSCRIPTION,
                models=[HarnessModelOption(id="gpt-6.1-sol")],
            )
        ],
    )
    codex_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling", harness="codex")
    db_conn.execute(
        "UPDATE agents_meta SET birth_config = %s WHERE id = %s",
        (
            Jsonb(
                {
                    "llm_model": "gpt-6.1-sol",
                    birth_config.EXTERNAL_PREPARATION_BIRTH_VERSION_KEY: (
                        birth_config.EXTERNAL_PREPARATION_BIRTH_VERSION
                    ),
                }
            ),
            codex_id,
        ),
    )
    db_conn.commit()
    ws_a = paths.workspace_path(two_runners.home_a, codex_id)
    ws_a.mkdir(parents=True)
    (ws_a / "solution.py").write_text("print('codex transferred')", encoding="utf-8")

    sess_dir_a = two_runners.home_a / "harness" / "sessions"
    sess_dir_a.mkdir(parents=True, exist_ok=True)
    sess_file_a = sess_dir_a / f"{codex_id}.codex.json"
    sess_file_a.write_text(
        json.dumps(
            {
                "agent_id": codex_id,
                "session_id": "codex-test-sess-1",
                "cwd": str(ws_a),
                "harness": "codex",
                "generation": 0,
                "model": "gpt-5",
                "created_at": "2026-11-01T00:00:00Z",
                "updated_at": "2026-11-01T00:00:00Z",
                "background": [],
                "context_digests": {},
            }
        ),
        encoding="utf-8",
    )

    resp = two_runners.client.post(
        f"/api/agents/{codex_id}/transfer",
        json={"to_machine": "runner-b", "operation_key": "missing-codex-transcript"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "transferred"

    ws_b = paths.workspace_path(two_runners.home_b, codex_id)
    assert (ws_b / "solution.py").read_text(encoding="utf-8") == "print('codex transferred')"
    assert not ws_a.exists()
    assert resp.json()["harnesses_not_transferred"] == ["codex"]
    assert not (two_runners.home_b / "harness" / "sessions" / f"{codex_id}.codex.json").exists()
    assert sess_file_a.exists()


def test_transfer_refuses_invalid_or_paused_targets(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    settled_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling")

    r_same = two_runners.client.post(
        f"/api/agents/{settled_id}/transfer",
        json={"to_machine": "runner-a", "operation_key": "same-agent"},
    )
    assert r_same.status_code == 409 and "already on machine" in r_same.json()["detail"]

    r_unknown = two_runners.client.post(
        f"/api/agents/{settled_id}/transfer",
        json={"to_machine": "ghost-box", "operation_key": "invalid-agent"},
    )
    assert r_unknown.status_code == 404

    r_missing_agent = two_runners.client.post(
        "/api/agents/999999/transfer",
        json={"to_machine": "runner-b", "operation_key": "missing-agent"},
    )
    assert r_missing_agent.status_code == 404

    db_conn.execute("UPDATE machines SET paused_at = now() WHERE name = 'runner-b'")
    db_conn.commit()
    r_paused = two_runners.client.post(
        f"/api/agents/{settled_id}/transfer",
        json={"to_machine": "runner-b", "operation_key": "paused-agent"},
    )
    assert r_paused.status_code == 409 and "paused" in r_paused.json()["detail"]


def test_transfer_refuses_an_over_budget_workspace_and_reports_both_axes(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    config_authority: ConfigAuthority,
) -> None:
    limits = workspace_transfer_limits_from_read_model(config_authority)
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling")
    ws_a = paths.workspace_path(two_runners.home_a, agent_id)
    ws_a.mkdir(parents=True)
    for index in range(limits.max_files + 1):
        (ws_a / f"entry-{index}").write_bytes(b"x")

    resp = two_runners.client.post(
        f"/api/agents/{agent_id}/transfer",
        json={"to_machine": "runner-b", "operation_key": "workspace-budget"},
    )

    assert resp.status_code == 413, resp.text
    detail = resp.json()["detail"]
    # meiva:note
    # The refusal states what the workspace holds beside the ceiling that refused it — in entries,
    # in bytes, and by the setting an operator raises — before anything is packed or moved.
    assert (
        f"{limits.max_files + 1} entries against the {limits.max_files}-entry ceiling "
        f"({WORKSPACE_TRANSFER_FILES_SETTING})" in detail
    )
    assert (
        f"{limits.max_files + 1} bytes against the {limits.max_bytes}-byte ceiling "
        f"({WORKSPACE_TRANSFER_BYTES_SETTING})" in detail
    )
    assert ws_a.is_dir()
    assert not paths.workspace_path(two_runners.home_b, agent_id).exists()
    meta_row = db_conn.execute(
        "SELECT machine, status FROM agents_meta WHERE id = %s", (agent_id,)
    ).fetchone()
    assert meta_row == ("runner-a", "idling")


@pytest.mark.parametrize("status", ["running", "idling"])
def test_self_transfer_appointment_has_no_submission_wake(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    status: str,
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status=status)
    before = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent_id,)
    ).fetchone()
    answer = two_runners.client.post(
        f"/api/agents/{agent_id}/transfer",
        params={"at": "+60s"},
        json={
            "source": f"agent:{agent_id}",
            "to_machine": "runner-b",
            "message": "moving",
            "operation_key": "transfer-appointment",
        },
    )
    assert answer.status_code == 200, answer.text
    schedule_id = answer.json()["schedule_id"]
    schedule = two_runners.client.get(f"/api/schedules/{schedule_id}")
    assert schedule.status_code == 200, schedule.text
    assert "--operation-key=transfer-appointment" in schedule.json()["script"]
    db_conn.commit()
    assert (
        db_conn.execute(
            "SELECT count(*) FROM inbound_messages WHERE agent_id=%s", (agent_id,)
        ).fetchone()
        == before
    )
    assert db_conn.execute(
        "SELECT machine,status FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone() == ("runner-a", status)


@pytest.mark.parametrize("relative", [False, True])
def test_transfer_appointment_replays_original_schedule(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection, relative: bool
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling")
    at = "+60s" if relative else (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    url = f"/api/agents/{agent_id}/transfer"
    body = {
        "source": f"agent:{agent_id}",
        "to_machine": "runner-b",
        "operation_key": "appointment-retry",
    }
    with ThreadPoolExecutor(max_workers=2) as clients:
        submissions = [
            clients.submit(two_runners.client.post, url, params={"at": at}, json=body)
            for _ in range(2)
        ]
        first, retry = (submission.result() for submission in submissions)
    assert first.status_code == 200, first.text
    assert retry.status_code == 200, retry.text
    assert retry.json() == first.json()

    moved = two_runners.client.post(url, json={**body, "operation_key": "move-before-retry"})
    assert moved.status_code == 200, moved.text
    after_move = two_runners.client.post(url, params={"at": at}, json=body)
    assert after_move.status_code == 200, after_move.text
    assert after_move.json() == first.json()

    changed = two_runners.client.post(url, params={"at": "+61s"}, json=body)
    assert changed.status_code == 409, changed.text
    assert "different" in changed.json()["detail"]
    assert db_conn.execute(
        "SELECT count(*) FROM schedules WHERE name LIKE %s", (f"transfer-{agent_id}-%",)
    ).fetchone() == (1,)


@pytest.mark.parametrize("at", [None, "+60s"])
def test_transfer_requires_a_caller_operation_key(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection, at: str | None
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling")
    response = two_runners.client.post(
        f"/api/agents/{agent_id}/transfer",
        params={"at": at} if at is not None else None,
        json={"source": f"agent:{agent_id}", "to_machine": "runner-b"},
    )
    assert response.status_code == 422, response.text
    assert "operation_key" in response.text


@pytest.mark.parametrize("status", ["idling"])
def test_scheduled_restart_fire_queues_target_restart(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    status: str,
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status=status)
    answer = two_runners.client.post(
        f"/api/agents/{agent_id}/restart/scheduled-attempt",
        json={
            "source": f"agent:{agent_id}",
            "message": "scheduled restart wake",
            "config_overlay": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
        },
    )
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "enqueued"
    db_conn.commit()
    assert db_conn.execute(
        "SELECT status FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone() == ("idling",)
    assert db_conn.execute(
        "SELECT content FROM inbound_messages WHERE agent_id=%s AND kind='restart'",
        (agent_id,),
    ).fetchall() == [("scheduled restart wake",)]


def test_scheduled_native_restart_claim_during_validation_notifies_both_actors(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    target = seed_transfer_agent(db_conn, machine="runner-a", status="idling")
    caller = seed_transfer_agent(db_conn, machine="runner-a", status="idling")
    db_conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (target,))

    def blocked_validation() -> bool:
        db_conn.execute("SELECT pg_stat_clear_snapshot()")
        row = db_conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname=current_database() "
            "AND wait_event_type='Lock' AND query LIKE 'SELECT config_overlay,birth_config,harness%FOR UPDATE%')"
        ).fetchone()
        assert row is not None
        return bool(row[0])

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            two_runners.client.post,
            f"/api/agents/{target}/restart/scheduled-attempt",
            json={
                "source": f"agent:{caller}",
                "message": "race attempt",
                "config_overlay": {"llm_model": "deepseek-flash", "reasoning_effort": "max"},
            },
        )
        try:
            poll_until(blocked_validation, timeout=5, what="gateway model validation row lock")
        finally:
            db_conn.commit()
        answer = future.result(timeout=15)
    assert answer.status_code >= 400, answer.text
    assert "must be idling" in answer.text
    db_conn.commit()
    assert db_conn.execute("SELECT status FROM agents_meta WHERE id=%s", (target,)).fetchone() == (
        "running",
    )
    assert (
        db_conn.execute(
            "SELECT kind FROM inbound_messages WHERE agent_id=%s AND kind = 'restart'",
            (target,),
        ).fetchall()
        == []
    )
    assert db_conn.execute(
        "SELECT agent_id FROM inbound_messages WHERE agent_id=ANY(%s) AND kind='chat' AND content LIKE 'Scheduled restart%%failed:%%' ORDER BY agent_id",
        ([target, caller],),
    ).fetchall() == [(target,), (caller,)]


def test_legacy_export_refuses_cutover_before_a_delayed_allocation(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection
) -> None:
    agent_id = seed_transfer_agent(db_conn, machine="runner-a", status="idling")
    workspace = paths.workspace_path(two_runners.home_a, agent_id)
    workspace.mkdir(parents=True)
    counter, pidfile = workspace / "live-writes", workspace / "writer.pid"
    command = shlex.join([sys.executable, "-u", str(_WORKSPACE_WRITER), str(counter), str(pidfile)])
    db_conn.execute(
        "INSERT INTO agent_shell_ttls (agent_id,session_id,expires_at) "
        "VALUES (%s,0,now()+interval '1 hour')",
        (agent_id,),
    )
    db_conn.commit()
    two_runners.source_pty.stop()
    source_socket = service_socket_path(run_dir(two_runners.home_a))
    source_socket.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="legacy-") as temp:
        legacy = PtyServiceProcess(Path(temp) / "old")
        legacy.home.mkdir()
        legacy.start()
        try:
            with legacy_fence_proxy(
                source_socket, service_socket_path(run_dir(legacy.home))
            ) as calls:
                delayed = DelayedNewProxy(Path(temp) / "delayed.sock", source_socket)
                try:
                    with pytest.raises(pty_client.ServiceUnavailableError):
                        pty_client.request(
                            "new",
                            socket_path=Path(temp) / "delayed.sock",
                            timeout=0.05,
                            name=f"meiva-agent-{agent_id}-shell-0-delayed",
                            cwd=str(workspace),
                            env={},
                            cmd=command,
                        )
                    assert delayed.accepted.wait(timeout=5)
                    response = two_runners.client.post(
                        f"/api/agents/{agent_id}/transfer",
                        json={"to_machine": "runner-b", "operation_key": "legacy-pty"},
                    )
                    assert response.status_code == 409, response.text
                    assert "atomic shell fence" in response.text
                    assert "fence_agent_shells" in calls and "list" in calls
                    assert not counter.exists()
                    _assert_source_did_not_cut_over(db_conn, two_runners, agent_id)
                    delayed.release.set()
                    assert delayed.completed.wait(timeout=5)
                    assert delayed.error is None
                    assert delayed.response is not None and delayed.response["ok"] is True
                    poll_until(
                        lambda: (counter.exists() and int(counter.read_text()) >= 3, counter),
                        what="a legacy delayed allocation to keep writing on the retained source",
                    )
                    _assert_terminal_fence(two_runners.home_a, agent_id, 2)
                    _assert_source_did_not_cut_over(db_conn, two_runners, agent_id)
                finally:
                    delayed.close()
        finally:
            legacy.stop()
