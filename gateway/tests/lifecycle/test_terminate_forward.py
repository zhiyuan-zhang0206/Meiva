from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import MachineIdentitySetter
from gateway.tests.auth.gateway_config import gateway_test_client, spawn_via_http
from gateway.tests.support.runner_ops.ops_stub import (
    RunnerOps,
    completed,
    runner_ops,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_OVERLAY_PROBE = Path(__file__).with_name("child_restart_overlay.py")


@pytest.fixture
def local_machine(
    set_machine_identity: MachineIdentitySetter, gateway_local_runner: RunnerOps
) -> MachineIdentityReader:
    """The gateway's own machine, serving as an agent-runner through its in-process ops route."""
    return set_machine_identity(role="agent-runner")


def _set_agent_machine(db_conn: psycopg.Connection, agent_id: int, machine: str) -> None:
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET machine = %s WHERE id = %s",
            (machine, agent_id),
        )
    db_conn.commit()


# meiva:note
# A restart's overlay is validated at the gateway: a valid one rides to the home runner
# unchanged, an invalid one is a 422 and never leaves the gateway.
def test_restart_overlay_is_validated_before_it_is_forwarded(
    local_machine: MachineIdentityReader, db_conn: psycopg.Connection
) -> None:
    with (
        runner_ops(db_conn, "remote-runner", {"lifecycle": completed({"status": "enqueued"})}) as (
            runner
        ),
        gateway_test_client(machine=local_machine) as client,
    ):
        agent_id = spawn_via_http(client, {}).json()["id"]
        _set_agent_machine(db_conn, agent_id, "remote-runner")
        valid = client.post(
            f"/api/agents/{agent_id}/restart",
            json={
                "message": "restarting",
                "config_overlay": {"completion_notice_policy": "hourly"},
            },
        )
        invalid = client.post(
            f"/api/agents/{agent_id}/restart",
            json={"message": "restarting", "config_overlay": {"completion_notice_policy": "bogus"}},
        )

    assert valid.status_code == 200
    assert valid.json() == {"status": "enqueued"}
    assert invalid.status_code == 422
    assert runner.payloads("lifecycle") == [
        {
            "path": f"/api/agents/{agent_id}/restart",
            "body": {
                "source": "user",
                "message": "restarting",
                "config_overlay": {"completion_notice_policy": "hourly"},
            },
        }
    ]


# meiva:note
# The gateway process builds only its own config domains; the restart overlay check must
# not construct the agent domain. Run it in a process with the gateway's profile.
def test_overlay_validation_needs_no_agent_domain_in_a_gateway_process(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")}
    env.update(MEIVA_HOME=str(home), MEIVA_CONFIG_FETCH="skip", MEIVA_PROCESS_PROFILE="gateway")
    # meiva:note
    # fixed argv, sys.executable is trusted.
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-X", "utf8", str(_OVERLAY_PROBE)],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
        "valid": "accepted",
        "invalid": "rejected",
    }
