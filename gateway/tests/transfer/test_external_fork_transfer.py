from __future__ import annotations

import uuid

import psycopg
from psycopg.types.json import Jsonb

from base import paths
from base.api_contracts.agent_contract import Harness, HarnessBilling
from base.config.tests.config_authority import config_authority as config_authority
from gateway.schemas.models import HarnessAvailability, HarnessModelOption
from gateway.tests.transfer.test_agent_transfer import (
    TwoRunnerCluster,
    seed_transfer_agent,
)
from gateway.tests.transfer.test_agent_transfer import (
    two_runners as two_runners,
)


def test_transfer_refuses_an_unsealed_external_fork(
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
    parent = seed_transfer_agent(db_conn, machine="runner-a", harness="codex")
    child = seed_transfer_agent(db_conn, machine="runner-a", status="terminated", harness="codex")
    _ = db_conn.execute(
        "UPDATE agents_meta SET fork_source_kind='external', fork_source_harness='codex', "
        "fork_source_machine='runner-a', fork_source_agent_id=%s, fork_source_locator=%s, "
        "fork_clone_op_id=%s, birth_config=%s WHERE id=%s",
        (parent, str(uuid.uuid4()), uuid.uuid4(), Jsonb({"llm_model": "gpt-6.1-sol"}), child),
    )
    db_conn.commit()
    paths.workspace_path(two_runners.home_a, child).mkdir(parents=True)

    response = two_runners.client.post(
        f"/api/agents/{child}/transfer",
        json={"to_machine": "runner-b", "operation_key": "unsealed-external-fork"},
    )

    assert response.status_code == 409, response.text
    assert "seal and bind its provider clone" in response.json()["detail"]
    assert db_conn.execute(
        "SELECT machine, status FROM agents_meta WHERE id=%s", (child,)
    ).fetchone() == ("runner-a", "terminated")
    assert not paths.workspace_path(two_runners.home_b, child).exists()
