from __future__ import annotations

import time

import psycopg
import pytest

from base.api_contracts.agent_contract import CrossMachineGatewayUnavailable
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from gateway.agents.launch import forward
from gateway.http.config import GatewayConfig
from gateway.tests.auth.gateway_config import (
    gateway_test_config,
    gateway_test_rpc,
)
from gateway.tests.support.runner_ops.ops_stub import (
    OpsCall,
    OpsReply,
    completed,
    refused,
    runner_ops,
)


# meiva:note
# An unreachable remote host must produce a gateway error before the caller's request
# deadline, without giving up retry-safe lifecycle dispatch.
def test_lifecycle_budget_defaults_are_short_and_retry_safe() -> None:
    config = gateway_test_config()
    assert config.lifecycle_attempt_timeout_seconds < 15.0
    assert config.lifecycle_deadline_seconds < 15.0
    assert config.lifecycle_retries == 1


# meiva:note
# A runner that fails once answers the retry: one extra attempt, the same dedup key.
@pytest.mark.asyncio
async def test_lifecycle_forward_retries_a_transient_failure_once_under_one_key(
    db_conn: psycopg.Connection, database_gate: ProcessDbGate
) -> None:
    attempts: list[OpsCall] = []

    def flaky(call: OpsCall) -> OpsReply:
        attempts.append(call)
        return refused(503, "restarting") if len(attempts) == 1 else completed({"status": "ok"})

    with runner_ops(db_conn, "flaky-runner", {"lifecycle": flaky}):
        result = await forward.enqueue_lifecycle(
            Database.from_settings(gate=database_gate),
            "flaky-runner",
            "/restart",
            {},
            config=gateway_test_config(),
            rpc=gateway_test_rpc(),
        )

    assert result == {"status": "ok"}
    assert len(attempts) == 2
    assert attempts[0].idempotency_key == attempts[1].idempotency_key
    assert attempts[0].idempotency_key is not None


# meiva:note
# A runner that never recovers costs `lifecycle_retries + 1` attempts, then a named 502.
@pytest.mark.asyncio
async def test_lifecycle_forward_gives_up_after_its_retry_budget(
    db_conn: psycopg.Connection, database_gate: ProcessDbGate
) -> None:
    with (
        runner_ops(db_conn, "down-runner", {"lifecycle": refused(503, "down")}) as runner,
        pytest.raises(CrossMachineGatewayUnavailable, match="down-runner"),
    ):
        await forward.enqueue_lifecycle(
            Database.from_settings(gate=database_gate),
            "down-runner",
            "/restart",
            {},
            config=gateway_test_config(lifecycle_retries=2),
            rpc=gateway_test_rpc(),
        )
    assert len(runner.calls_of("lifecycle")) == 3


# meiva:note
# A runner that accepts the connection and never answers is still bounded at the
# router boundary, where the user receives a named 502 instead of silence.
@pytest.mark.asyncio
async def test_lifecycle_forward_deadline_becomes_a_clear_gateway_error(
    db_conn: psycopg.Connection, database_gate: ProcessDbGate
) -> None:
    deadline = 0.3

    def silent(call: OpsCall) -> OpsReply:
        time.sleep(deadline * 4)
        return completed({})

    config: GatewayConfig = gateway_test_config(lifecycle_deadline_seconds=deadline)
    started = time.monotonic()
    with (
        runner_ops(db_conn, "silent-runner", {"lifecycle": silent}),
        pytest.raises(CrossMachineGatewayUnavailable, match="did not answer"),
    ):
        await forward.enqueue_lifecycle(
            Database.from_settings(gate=database_gate),
            "silent-runner",
            "/restart",
            {},
            config=config,
            rpc=gateway_test_rpc(),
        )
    assert time.monotonic() - started < deadline * 4
