# meiva:link gateway/agents/docs/agent-transfer.md

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from threading import Event, Thread

import psycopg
import pytest
from fastapi import HTTPException, Request
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from base import paths
from base.db.tests.lost_ack import LostAckPool
from base.db.transaction import ConnectionSource
from gateway.agents.transfer.authority import Operation, reserve_operation
from gateway.agents.transfer.dependencies import transfer_deps
from gateway.agents.transfer.router import (
    CutoverConflictError,
    commit_cutover_blocking,
    execute_agent_transfer,
    recover_cutover_result,
)
from gateway.tests.transfer.test_agent_transfer import TwoRunnerCluster, seed_transfer_agent
from gateway.tests.transfer.test_agent_transfer import two_runners as two_runners
from ops.agent_transfer.results import TransferResult, read_result
from ops.rpc_schemas.transfer import TransferAgentRequest, TransferAgentResponse

_DIGEST = "a" * 64


def _prepared(
    pool: ConnectionSource,
    conn: psycopg.Connection,
    *,
    key: str,
) -> tuple[TransferAgentRequest, TransferResult]:
    agent_id = seed_transfer_agent(conn, status="terminated")
    request = TransferAgentRequest(to_machine="runner-b", operation_key=key)
    ticket = reserve_operation(
        pool,
        Operation.of("cluster:administrator", key, agent_id, request),
        agent_id=agent_id,
        transfer_id=key,
        from_machine="runner-a",
        to_machine="runner-b",
        source_harness="meiva",
    )
    receipt = TransferAgentResponse(
        agent_id=agent_id,
        transfer_id=ticket.transfer_id,
        from_machine="runner-a",
        to_machine="runner-b",
        agent_status="idling",
        files_transferred=1,
        bytes_transferred=9,
    )
    expected_digest = replace(ticket, source_cut=2, source_digest=_DIGEST).bound_staging_digest()
    _ = conn.execute(
        "UPDATE runtime_transfer_results SET target_prepared = true, sealed = true, "
        "source_cut = 2, source_digest = %s, staging_digest = %s, receipt = %s "
        "WHERE transfer_id = %s",
        (_DIGEST, expected_digest, Jsonb(receipt.model_dump(mode="json")), ticket.transfer_id),
    )
    conn.commit()
    return request, ticket


def _placement(conn: psycopg.Connection, agent_id: int) -> tuple[object, ...] | None:
    return conn.execute(
        "SELECT machine, status, transfer_revision, workspace_generation, "
        "runtime_owner IS NOT NULL, runtime_generation IS NOT NULL FROM agents_meta WHERE id = %s",
        (agent_id,),
    ).fetchone()


@pytest.mark.asyncio
async def test_real_commit_loses_its_ack_and_completes_forward_once(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    agent_id = seed_transfer_agent(db_conn, status="terminated")
    source = paths.workspace_path(two_runners.home_a, agent_id)
    source.mkdir(parents=True)
    (source / "proof.txt").write_text("sealed T1 data", encoding="utf-8")
    body = TransferAgentRequest(to_machine="runner-b", operation_key="lost-commit-ack")
    deps = transfer_deps(Request({"type": "http", "app": two_runners.client.app}))
    fault = LostAckPool(deps.db_pool, lose_on=1, message="placement committed, ACK dropped")
    receipt = await execute_agent_transfer(
        deps,
        agent_id=agent_id,
        body=body,
        principal="cluster:administrator",
        cutover_pool=fault,
    )
    assert fault.lent == 1 and receipt.transfer_id is not None
    result = read_result(db_conn, receipt.transfer_id)
    assert result is not None and result.state == "COMMITTED" and result.launched
    assert result.staging_digest == result.bound_staging_digest()
    assert _placement(db_conn, agent_id) == (
        "runner-b",
        "idling",
        1,
        receipt.transfer_id,
        False,
        False,
    )
    assert not source.exists()
    target = paths.workspace_path(two_runners.home_b, agent_id)
    assert (target / "proof.txt").read_text(encoding="utf-8") == "sealed T1 data"
    replayed = await execute_agent_transfer(
        deps, agent_id=agent_id, body=body, principal="cluster:administrator"
    )
    assert replayed == receipt
    assert db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id = %s AND kind = 'resurrect'",
        (agent_id,),
    ).fetchone() == (1,)


class DisconnectBeforeCommit:
    def __init__(self, pool: ConnectionSource) -> None:
        self.pool = pool

    @contextmanager
    def connection(self, timeout: float | None = None) -> Generator[psycopg.Connection]:
        with self.pool.connection(timeout=timeout) as conn:
            yield conn
            conn.close()
            raise psycopg.OperationalError("connection closed before COMMIT")


@pytest.mark.asyncio
async def test_real_disconnect_before_commit_cleans_only_its_staging(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    agent_id = seed_transfer_agent(db_conn, status="terminated")
    source = paths.workspace_path(two_runners.home_a, agent_id)
    target = paths.workspace_path(two_runners.home_b, agent_id)
    for workspace, content in ((source, "source"), (target, "pre-existing target")):
        workspace.mkdir(parents=True)
        (workspace / "proof.txt").write_text(content, encoding="utf-8")
    body = TransferAgentRequest(to_machine="runner-b", operation_key="disconnect-before-commit")
    deps = transfer_deps(Request({"type": "http", "app": two_runners.client.app}))
    with pytest.raises(HTTPException, match="aborted before placement committed"):
        _ = await execute_agent_transfer(
            deps,
            agent_id=agent_id,
            body=body,
            principal="cluster:administrator",
            cutover_pool=DisconnectBeforeCommit(deps.db_pool),
        )

    result = Operation.of(
        "cluster:administrator", "disconnect-before-commit", agent_id, body
    ).lookup(deps.db_pool)
    assert result is not None and result.state == "ABORTED"
    assert result.staging_digest == result.bound_staging_digest()
    assert _placement(db_conn, agent_id) == ("runner-a", "terminated", 0, None, True, True)
    with pytest.raises(CutoverConflictError, match="Original source placement"):
        _ = commit_cutover_blocking(deps.db_pool, ticket=result, body=body)
    assert (source / "proof.txt").read_text(encoding="utf-8") == "source"
    assert (target / "proof.txt").read_text(encoding="utf-8") == "pre-existing target"
    assert list(target.parent.glob(f".transfer-{agent_id}-*")) == []


class PausedCommit:
    def __init__(self, pool: ConnectionSource) -> None:
        self.pool = pool
        self.entered = Event()
        self.resume = Event()

    @contextmanager
    def connection(self, timeout: float | None = None) -> Generator[psycopg.Connection]:
        with self.pool.connection(timeout=timeout) as conn:
            yield conn
            self.entered.set()
            assert self.resume.wait(5)


def test_abort_checks_the_result_after_a_late_real_commit(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
) -> None:
    pool: ConnectionPool = two_runners.client.app.state.db_pool
    body, ticket = _prepared(pool, db_conn, key="3" * 32)
    pause = PausedCommit(pool)
    observed: list[str] = []
    read_started = Event()
    read_done = Event()

    def commit() -> None:
        result, _ = commit_cutover_blocking(pause, ticket=ticket, body=body)
        observed.append(result.state)

    def recover() -> None:
        read_started.set()
        observed.append(recover_cutover_result(pool, ticket).state)
        read_done.set()

    commit_worker = Thread(target=commit)
    commit_worker.start()
    recovery_worker = Thread(target=recover)
    try:
        assert pause.entered.wait(5)
        recovery_worker.start()
        assert read_started.wait(5)
        assert not read_done.wait(0.1)
    finally:
        pause.resume.set()
        commit_worker.join(5)
        if recovery_worker.ident is not None:
            recovery_worker.join(5)
    assert observed == ["COMMITTED", "COMMITTED"]
    assert _placement(db_conn, ticket.agent_id) == (
        "runner-b",
        "terminated",
        1,
        ticket.transfer_id,
        False,
        False,
    )
