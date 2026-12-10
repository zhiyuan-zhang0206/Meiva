from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Mapping
from dataclasses import replace
from multiprocessing import get_context
from pathlib import Path
from typing import cast

import httpx
import psycopg
import pytest
from fastapi import HTTPException, Request
from psycopg_pool import ConnectionPool

from base import paths
from base.cluster.machine import GatewayAccess, gateway_auth_headers
from base.db import Database
from gateway.agents.transfer.authority import Operation, reserve_operation
from gateway.agents.transfer.dependencies import transfer_deps
from gateway.agents.transfer.router import execute_agent_transfer
from gateway.tests.transfer.test_agent_transfer import TwoRunnerCluster, seed_transfer_agent
from gateway.tests.transfer.test_agent_transfer import two_runners as two_runners
from gateway.tests.transfer.test_transfer_fences import dispatch_without_rpc_key
from ops.agent_transfer.budget import WorkspaceTransferLimits
from ops.agent_transfer.operations import TransferRunner
from ops.agent_transfer.results import read_result
from ops.cluster.rpc import ClusterOpUnreachable, RpcClient
from ops.rpc_schemas import (
    OpStatus,
    TransferAgentRequest,
    TransferAgentResponse,
    WorkspaceExportRequest,
)
from ops.rpc_schemas.transfer import WorkspaceTransferPreparePayload

_EXIT_AFTER_CLAIM = 73


def _disconnect_stage_worker(
    db_url: str,
    home: Path,
    payload: WorkspaceTransferPreparePayload,
    limits: WorkspaceTransferLimits,
    bundle: bytes | None,
) -> None:
    with ConnectionPool[psycopg.Connection](db_url, min_size=1, max_size=1, open=False) as pool:
        runner = TransferRunner(pool, "runner-b", home)
        with runner.claim(payload, "stage") as (local, ticket):
            if bundle is not None:
                assert ticket.source_digest is not None
                _ = local.stage(
                    ticket.transfer_id, bundle, digest=ticket.source_digest, limits=limits
                )
            os._exit(_EXIT_AFTER_CLAIM)


def _seal_and_export(
    cluster: TwoRunnerCluster, payload: WorkspaceTransferPreparePayload, access: GatewayAccess
) -> bytes:
    seal = dispatch_without_rpc_key(
        cluster,
        cluster.runner_a,
        "workspace_transfer_seal",
        {**payload.model_dump(), "source": "user"},
    )
    assert seal.status == OpStatus.COMPLETED, seal
    prepare = dispatch_without_rpc_key(
        cluster, cluster.runner_b, "workspace_transfer_prepare", payload.model_dump()
    )
    assert prepare.status == OpStatus.COMPLETED, prepare
    with httpx.Client(trust_env=False, timeout=10.0) as client:
        exported = client.post(
            f"{cluster.runner_a.url}/workspace/export",
            headers=gateway_auth_headers(access),
            json=WorkspaceExportRequest(
                agent_id=payload.agent_id, transfer_id=payload.transfer_id
            ).model_dump(),
        )
    _ = exported.raise_for_status()
    return exported.content


def _crash_stage_process(
    db_url: str,
    home: Path,
    payload: WorkspaceTransferPreparePayload,
    limits: WorkspaceTransferLimits,
    bundle: bytes | None,
) -> None:
    worker = get_context("spawn").Process(
        target=_disconnect_stage_worker,
        args=(db_url, home, payload, limits, bundle),
    )
    worker.start()
    try:
        worker.join(timeout=10.0)
        assert worker.exitcode == _EXIT_AFTER_CLAIM
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
        worker.close()


def _assert_stage_claim(conn: psycopg.Connection, transfer_id: str) -> None:
    ticket = read_result(conn, transfer_id)
    assert ticket is not None
    assert (ticket.state, ticket.action, ticket.staging_digest) == ("PREPARED", "stage", None)


def _assert_source_disconnect_preserves_claim(
    conn: psycopg.Connection,
    cluster: TwoRunnerCluster,
    endpoint: str,
    request: TransferAgentRequest,
    transfer_id: str,
) -> None:
    _ = conn.execute(
        "UPDATE machines SET gateway_url = %s WHERE name = %s",
        ("http://127.0.0.1:1", cluster.runner_a.name),
    )
    conn.commit()
    try:
        reply = cluster.client.post(endpoint, json=request.model_dump())
        assert reply.status_code == 503, reply.text
        assert "Retry with the same operation key" in reply.text
        _assert_stage_claim(conn, transfer_id)
    finally:
        _ = conn.execute(
            "UPDATE machines SET gateway_url = %s WHERE name = %s",
            (cluster.runner_a.url, cluster.runner_a.name),
        )
        conn.commit()


@pytest.mark.parametrize("durable_bundle", [False, True])
def test_same_key_recovers_after_stage_worker_disconnect(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    db_url: str,
    *,
    durable_bundle: bool,
) -> None:
    agent_id = seed_transfer_agent(db_conn, status="idling")
    source = paths.workspace_path(two_runners.home_a, agent_id)
    source.mkdir(parents=True)
    source_file = source / "proof.txt"
    _ = source_file.write_text("sealed bytes", encoding="utf-8")
    deps = transfer_deps(Request({"type": "http", "app": two_runners.client.app}))
    request = TransferAgentRequest(to_machine="runner-b", operation_key="interrupted-stage")
    ticket = reserve_operation(
        deps.db_pool,
        Operation.of("cluster:administrator", agent_id, request),
        agent_id=agent_id,
        transfer_id="4" * 32,
        from_machine="runner-a",
        to_machine="runner-b",
        source_harness="meiva",
    )
    payload = WorkspaceTransferPreparePayload(agent_id=agent_id, transfer_id=ticket.transfer_id)
    bundle = _seal_and_export(two_runners, payload, deps.access)
    digest = hashlib.sha256(bundle).hexdigest()
    _crash_stage_process(
        db_url, two_runners.home_b, payload, deps.limits, bundle if durable_bundle else None
    )
    _assert_stage_claim(db_conn, ticket.transfer_id)

    _ = source_file.write_text("changed after the export", encoding="utf-8")
    endpoint = f"/api/agents/{agent_id}/transfer"
    if not durable_bundle:
        _assert_source_disconnect_preserves_claim(
            db_conn, two_runners, endpoint, request, ticket.transfer_id
        )
    reply = two_runners.client.post(endpoint, json=request.model_dump())
    assert reply.status_code == 200, reply.text
    assert reply.json()["transfer_id"] == ticket.transfer_id
    result = read_result(db_conn, ticket.transfer_id)
    assert result is not None and result.state == "COMMITTED" and result.action is None
    assert result.source_digest == digest
    assert result.staging_digest == result.bound_staging_digest()
    target = paths.workspace_path(two_runners.home_b, agent_id)
    assert (target / "proof.txt").read_text(encoding="utf-8") == "sealed bytes"
    submissions = two_runners.runner_b.payloads("workspace_transfer_import")
    assert [p["bundle_sha256"] for p in submissions] == [digest] * (1 if durable_bundle else 3)
    assert [p["bundle_bytes"] for p in submissions] == (
        [0] if durable_bundle else [0, 0, len(bundle)]
    )
    assert not two_runners.runner_b.payloads("workspace_transfer_abort")
    assert two_runners.client.post(endpoint, json=request.model_dump()).json() == reply.json()
    assert len(two_runners.runner_b.payloads("workspace_transfer_launch")) == 1


class _AnswerLostOnce:
    def __init__(self, inner: RpcClient, lost: set[str]) -> None:
        self._inner = inner
        self._lost = set(lost)

    async def dispatch_to_machine(
        self,
        db: Database,
        target_machine: str,
        kind: str,
        payload: Mapping[str, object],
        *,
        timeout_s: float | None = None,
        retries: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        for _ in range((retries or 0) + 1):
            answer = await self._inner.dispatch_to_machine(
                db,
                target_machine,
                kind,
                payload,
                timeout_s=timeout_s,
                retries=0,
                idempotency_key=idempotency_key,
            )
            if kind not in self._lost:
                return answer
            self._lost.discard(kind)
        raise ClusterOpUnreachable(f"the answer of {kind} on {target_machine!r} was lost")


def _transfer_with_lost_answers(
    cluster: TwoRunnerCluster, agent_id: int, key: str, lost: set[str]
) -> TransferAgentResponse:
    deps = transfer_deps(Request({"type": "http", "app": cluster.client.app}))
    rpc = cast(RpcClient, _AnswerLostOnce(deps.rpc, lost))
    body = TransferAgentRequest(to_machine="runner-b", operation_key=key)
    return asyncio.run(
        execute_agent_transfer(
            replace(deps, rpc=rpc), agent_id=agent_id, body=body, principal="cluster:administrator"
        )
    )


def test_a_staging_and_promoting_step_whose_answer_is_lost_still_completes_the_transfer(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection
) -> None:
    agent_id = seed_transfer_agent(db_conn, status="idling")
    source = paths.workspace_path(two_runners.home_a, agent_id)
    source.mkdir(parents=True)
    _ = (source / "proof.txt").write_text("lost answers", encoding="utf-8")

    receipt = _transfer_with_lost_answers(
        two_runners,
        agent_id,
        "lost-answers",
        {"workspace_transfer_import", "workspace_transfer_promote"},
    )

    result = read_result(db_conn, receipt.transfer_id or "")
    assert result is not None and (result.state, result.launched) == ("COMMITTED", True)
    target = paths.workspace_path(two_runners.home_b, agent_id)
    assert (target / "proof.txt").read_text(encoding="utf-8") == "lost answers"
    assert len(two_runners.runner_b.payloads("workspace_transfer_import")) == 2
    assert len(two_runners.runner_b.payloads("workspace_transfer_promote")) == 2


def test_a_step_without_an_answer_after_the_cutover_is_reported_as_committed_and_finishes_on_retry(
    two_runners: TwoRunnerCluster, db_conn: psycopg.Connection
) -> None:
    agent_id = seed_transfer_agent(db_conn, status="idling")
    source = paths.workspace_path(two_runners.home_a, agent_id)
    source.mkdir(parents=True)
    _ = (source / "proof.txt").write_text("no answer", encoding="utf-8")
    key = "no-answer"

    with pytest.raises(HTTPException) as unresolved:
        _ = _transfer_with_lost_answers(two_runners, agent_id, key, {"workspace_transfer_ready"})
    assert unresolved.value.status_code == 503
    assert "is committed" in str(unresolved.value.detail)
    assert "Retry with the same operation key" in str(unresolved.value.detail)

    receipt = _transfer_with_lost_answers(two_runners, agent_id, key, set())
    result = read_result(db_conn, receipt.transfer_id or "")
    assert result is not None and (result.state, result.launched) == ("COMMITTED", True)
