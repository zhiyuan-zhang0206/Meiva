# meiva:note
# Gateway coordinator for `POST /api/agents/{agent_id}/transfer` and the internal bundle-pull route
# `GET /api/internal/agent-transfers/{transfer_id}/bundle`.
#
# Orchestrates precheck, step-1 termination on from_machine when idling, target prepare, source
# export while terminated, request-scoped bundle staging and target import, atomic
# `SELECT ... FOR UPDATE` Postgres cutover (with target rollback on CAS conflict), step-3 wake
# (`resurrect-explicit`) on to_machine with completion message, and post-commit workspace retirement.
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import replace
from typing import Annotated, Literal

import httpx
import psycopg
from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

from base import telemetry
from base.api_contracts.agent_contract import Harness
from base.clock.ids import new_uuid
from base.cluster.machine import gateway_auth_headers
from base.db.rows import query_one
from base.db.transaction import ConnectionSource, write_transaction
from base.events.live.announce import publish_agent_updated
from base.telemetry.audit_events import prepare_event_log, record_audit
from gateway.agents.transfer.authority import Operation, reserve_operation
from gateway.agents.transfer.dependencies import TransferDeps, transfer_deps
from gateway.agents.transfer.harness_precheck import validate_agent_transfer_harness
from gateway.agents.transfer.rows import (
    AgentMetaRow,
    LifecycleRow,
    MachineRow,
    TargetGateRow,
    UploadBatchRow,
)
from gateway.agents.transfer.scheduled import schedule_transfer
from gateway.agents.transfer.transfer_plan import (
    AgentRowFacts,
    AgentTransferSnapshot,
    MachineFacts,
    PendingLifecycleFact,
    PendingUploadFact,
    TransferPlan,
    TransferPrecheckFacts,
    TransferRefusal,
    check_agent_state,
    check_blocking_activity,
    compose_transfer_wake_message,
    evaluate_precheck,
    verify_cutover_cas,
)
from gateway.http.auth.request_principal import AuthPrincipal
from ops.agent_transfer import (
    WorkspaceTransferBundleRequiredError,
    WorkspaceTransferConflictError,
    WorkspaceTransferCorruptError,
    WorkspaceTransferLimits,
    WorkspaceTransferTooLargeError,
    check_bundle_stream_size,
    decode_bundle,
)
from ops.agent_transfer.results import (
    TransferResult,
    TransferSchemaUnavailableError,
    abort_or_read,
    lock_placement,
    require_no_claim,
    require_result,
)
from ops.cluster.rpc import ClusterOpFailed, ClusterOpUnreachable
from ops.rpc_schemas import (
    OpKind,
    TransferAgentRequest,
    TransferAgentResponse,
    WorkspaceBundleManifest,
    WorkspaceExportRequest,
    WorkspaceTransferAbortPayload,
    WorkspaceTransferFinalizePayload,
    WorkspaceTransferImportPayload,
    WorkspaceTransferImportResult,
    WorkspaceTransferPreparePayload,
)
from ops.rpc_schemas.transfer import WorkspaceTransferLaunchPayload, WorkspaceTransferSealPayload

router = APIRouter()
_log = logging.getLogger(__name__)

_PREPARE_TIMEOUT_S = 15.0
_EXPORT_TIMEOUT_S = 90.0
_IMPORT_TIMEOUT_S = 90.0
_LONG_STEP_RETRIES = 1


def _query_agent_facts(conn: psycopg.Connection, agent_id: int) -> AgentRowFacts | None:
    row = query_one(
        conn,
        AgentMetaRow,
        "SELECT machine, status, harness FROM agents_meta WHERE id = %s",
        (agent_id,),
    )
    if row is None:
        return None
    return AgentRowFacts(
        agent_id=agent_id, machine=row.machine, status=row.status, harness=row.harness
    )


def _query_blocking_facts(
    conn: psycopg.Connection, agent_id: int
) -> tuple[PendingLifecycleFact | None, PendingUploadFact | None]:
    lc = query_one(
        conn,
        LifecycleRow,
        "SELECT kind, status FROM inbound_messages "
        "WHERE agent_id = %s AND kind = 'restart' "
        "AND status IN ('pending', 'claimed') ORDER BY id LIMIT 1",
        (agent_id,),
    )
    pending_lc = PendingLifecycleFact(kind=lc.kind, status=lc.status) if lc else None

    up = query_one(
        conn,
        UploadBatchRow,
        "SELECT batch_id, state FROM upload_delivery_batches "
        "WHERE agent_id = %s AND state IN ('receiving', 'pending') ORDER BY batch_id LIMIT 1",
        (agent_id,),
    )
    pending_up = PendingUploadFact(batch_id=up.batch_id, state=up.state) if up else None
    return pending_lc, pending_up


def _query_machine_facts(conn: psycopg.Connection, name: str) -> MachineFacts | None:
    row = query_one(
        conn,
        MachineRow,
        "SELECT gateway_url, role, paused_at IS NOT NULL AS paused, "
        "stopped_at IS NOT NULL AS stopped FROM machines WHERE name = %s",
        (name,),
    )
    if row is None:
        return None
    return MachineFacts(
        name=name,
        gateway_url=row.gateway_url,
        roles=tuple(row.role or ()),
        paused=row.paused,
        stopped=row.stopped,
    )


def _precheck_blocking(
    pool: ConnectionPool, agent_id: int, to_machine: str, *, allow_running: bool = False
) -> TransferPlan | TransferRefusal:
    with pool.connection() as conn:
        agent = _query_agent_facts(conn, agent_id)
        if agent is None:
            return evaluate_precheck(
                TransferPrecheckFacts(agent=None, agent_id=agent_id, to_machine=to_machine)
            )
        if allow_running and agent.status == "running":
            agent = replace(agent, status="idling")
        pending_lc, pending_up = _query_blocking_facts(conn, agent_id)
        return evaluate_precheck(
            TransferPrecheckFacts(
                agent=agent,
                agent_id=agent_id,
                to_machine=to_machine,
                pending_lifecycle=pending_lc,
                pending_upload=pending_up,
                source_machine=_query_machine_facts(conn, agent.machine),
                target_machine=_query_machine_facts(conn, to_machine),
            )
        )


def _verify_reserved_idle_source(pool: ConnectionSource, ticket: TransferResult) -> None:
    with write_transaction(pool) as conn:
        agent_id = ticket.agent_id
        placement = lock_placement(conn, agent_id)
        current = require_result(conn, ticket.transfer_id, agent_id)
        if current.state != "PREPARED" or not current.on_source(placement):
            raise WorkspaceTransferConflictError("Source transfer reservation is no longer current")
        from_machine = ticket.from_machine
        agent = _query_agent_facts(conn, agent_id)
        if agent is None:
            raise HTTPException(404, f"agent {agent_id} does not exist")
        if agent.machine != from_machine:
            raise HTTPException(
                409,
                f"agent {agent_id} moved from {from_machine!r} to {agent.machine!r} during transfer",
            )
        state_refusal = check_agent_state(agent)
        if isinstance(state_refusal, TransferRefusal):
            raise HTTPException(state_refusal.status_code, state_refusal.detail)

        pending_lc, pending_up = _query_blocking_facts(conn, agent_id)
        activity_refusal = check_blocking_activity(
            TransferPrecheckFacts(
                agent=agent,
                agent_id=agent_id,
                to_machine="",
                pending_lifecycle=pending_lc,
                pending_upload=pending_up,
            )
        )
        if activity_refusal is not None:
            raise HTTPException(activity_refusal.status_code, activity_refusal.detail)


async def _fetch_source_export(
    source_ops_url: str,
    export_req: WorkspaceExportRequest,
    headers: dict[str, str],
    *,
    limits: WorkspaceTransferLimits,
) -> bytes:
    url = f"{source_ops_url.rstrip('/')}/workspace/export"
    try:
        async with (
            httpx.AsyncClient(
                timeout=httpx.Timeout(_EXPORT_TIMEOUT_S, connect=5.0), trust_env=False
            ) as client,
            client.stream(
                "POST", url, json=export_req.model_dump(mode="json"), headers=headers
            ) as response,
        ):
            if response.status_code != 200:
                raw_err = (await response.aread()).decode("utf-8", errors="replace").strip()
                detail = raw_err or f"source workspace export returned HTTP {response.status_code}"
                status = response.status_code if response.status_code in (409, 413, 422) else 503
                raise HTTPException(status, detail)
            buf = bytearray()
            async for chunk in response.aiter_bytes():
                buf.extend(chunk)
                check_bundle_stream_size(len(buf), limits=limits)
            return bytes(buf)
    except httpx.HTTPError as exc:
        raise HTTPException(
            503, f"source machine failed to export workspace at {url}: {exc}"
        ) from exc


def _decode_and_digest_bundle(
    bundle_bytes: bytes,
    *,
    agent_id: int,
    transfer_id: str,
    limits: WorkspaceTransferLimits,
) -> tuple[WorkspaceBundleManifest, str]:
    manifest, _tar = decode_bundle(
        bundle_bytes,
        expected_agent_id=agent_id,
        expected_transfer_id=transfer_id,
        limits=limits,
    )
    return manifest, hashlib.sha256(bundle_bytes).hexdigest()


class CutoverConflictError(Exception):
    pass


def _require_cutover_target(conn: psycopg.Connection, machine: str) -> None:
    target_row = query_one(
        conn,
        TargetGateRow,
        "SELECT paused_at IS NOT NULL AS paused, stopped_at IS NOT NULL AS stopped, "
        "'agent-runner' = ANY(role) AS runs_agents "
        "FROM machines WHERE name = %s FOR SHARE",
        (machine,),
    )
    if target_row is None or not target_row.runs_agents:
        raise CutoverConflictError(
            f"target machine {machine!r} is no longer an active agent-runner"
        )
    if target_row.paused or target_row.stopped:
        raise CutoverConflictError(
            f"target machine {machine!r} became paused or stopped during transfer"
        )


# meiva:note
# Atomically commit the cross-machine ownership cutover under `SELECT ... FOR UPDATE` on
# `agents_meta`, failing closed with `CutoverConflictError` if any fenced attribute or blocking
# relation changed while the workspace bundle was transferred.
def commit_cutover_blocking(
    pool: ConnectionSource,
    *,
    ticket: TransferResult,
    body: TransferAgentRequest,
) -> tuple[TransferResult, telemetry.Event | None]:
    with write_transaction(pool) as conn:
        agent_id = ticket.agent_id
        placement = lock_placement(conn, agent_id)
        ticket = require_result(conn, ticket.transfer_id, agent_id)
        if ticket.state == "COMMITTED":
            return ticket, None
        if ticket.state != "PREPARED" or not ticket.on_source(placement):
            raise CutoverConflictError("Original source placement no longer holds")
        require_no_claim(conn, agent_id)
        if (
            not ticket.sealed
            or not ticket.target_prepared
            or ticket.staging_digest is None
            or ticket.staging_digest != ticket.bound_staging_digest()
            or ticket.source_cut != placement.session_index
        ):
            raise CutoverConflictError("Sealed source cut and verified target staging do not match")
        snapshot = AgentTransferSnapshot(
            agent_id=agent_id,
            from_machine=ticket.from_machine,
            status="idling",
            harness=ticket.source_harness,
        )
        _require_cutover_target(conn, ticket.to_machine)

        current = _query_agent_facts(conn, snapshot.agent_id)
        cas_error = verify_cutover_cas(snapshot, current)
        if cas_error is not None:
            raise CutoverConflictError(cas_error)

        pending_lc, pending_up = _query_blocking_facts(conn, snapshot.agent_id)
        if pending_lc is not None:
            raise CutoverConflictError(
                f"agent {snapshot.agent_id} queued a {pending_lc.kind!r} command during transfer"
            )
        if pending_up is not None:
            raise CutoverConflictError(
                f"agent {snapshot.agent_id} started an upload delivery batch during transfer"
            )

        receipt = ticket.response()
        conn.execute(
            "UPDATE runtime_transfer_results SET state = 'COMMITTED' WHERE transfer_id = %s",
            (ticket.transfer_id,),
        )
        conn.execute("DELETE FROM agent_shell_ttls WHERE agent_id = %s", (snapshot.agent_id,))
        conn.execute(
            "UPDATE agents_meta SET machine = %s, runtime_owner = NULL, "
            "runtime_generation = NULL, liveness_state = 'unknown', last_probe_at = NULL, "
            "transfer_revision = transfer_revision + 1, workspace_generation = %s WHERE id = %s",
            (ticket.to_machine, ticket.transfer_id, snapshot.agent_id),
        )

        prepared_event = record_audit(
            conn,
            prepare_event_log(
                event_type="transfer",
                agent_id=snapshot.agent_id,
                source=body.source,
                payload={
                    "from_machine": snapshot.from_machine,
                    "to_machine": ticket.to_machine,
                    "transfer_id": ticket.transfer_id,
                    "staging_digest": ticket.staging_digest,
                    "files_transferred": receipt.files_transferred,
                    "bytes_transferred": receipt.bytes_transferred,
                    "killed_shell_sessions": receipt.killed_shell_sessions,
                },
            ),
        )
        committed = require_result(conn, ticket.transfer_id, agent_id)
    return committed, prepared_event


async def _dispatch_transfer(
    deps: TransferDeps,
    kind: OpKind,
    machine: str,
    payload: BaseModel,
    *,
    timeout_s: float = _PREPARE_TIMEOUT_S,
    retries: int = 0,
) -> dict[str, object]:
    try:
        return await deps.rpc.dispatch_to_machine(
            deps.db,
            target_machine=machine,
            kind=kind,
            payload=payload.model_dump(mode="json"),
            timeout_s=timeout_s,
            retries=retries,
        )
    except ClusterOpUnreachable as exc:
        raise HTTPException(503, f"Transfer {kind} on {machine!r} is unreachable: {exc}") from exc
    except ClusterOpFailed as exc:
        reason = exc.result.get("reason")
        detail = str(exc.result.get("error") or f"Transfer {kind} failed on {machine!r}")
        if reason == WorkspaceTransferBundleRequiredError.reason:
            raise WorkspaceTransferBundleRequiredError(detail) from exc
        status = {"transfer_too_large": 413, "transfer_conflict": 409}.get(str(reason), 502)
        raise HTTPException(status, detail) from exc


async def _cleanup_best_effort(
    deps: TransferDeps,
    ticket: TransferResult,
    role: Literal["source", "target"],
) -> bool:
    try:
        if ticket.state == "ABORTED":
            await _dispatch_transfer(
                deps,
                "workspace_transfer_abort",
                ticket.to_machine,
                WorkspaceTransferAbortPayload(
                    agent_id=ticket.agent_id, transfer_id=ticket.transfer_id
                ),
            )
        else:
            await _dispatch_transfer(
                deps,
                "workspace_transfer_finalize",
                ticket.from_machine if role == "source" else ticket.to_machine,
                WorkspaceTransferFinalizePayload(
                    agent_id=ticket.agent_id,
                    transfer_id=ticket.transfer_id,
                    role=role,
                ),
            )
    except Exception:
        _log.warning("Transfer %s %s cleanup is pending", ticket.transfer_id, role, exc_info=True)
        return False
    return True


def _source_url(pool: ConnectionSource, machine: str) -> str:
    with pool.connection() as conn:
        facts = _query_machine_facts(conn, machine)
    if facts is None or facts.stopped or not facts.gateway_url:
        raise HTTPException(503, f"Source machine {machine!r} has no reachable ops URL")
    return facts.gateway_url


async def _prepare_cutover(
    deps: TransferDeps,
    ticket: TransferResult,
    body: TransferAgentRequest,
) -> None:
    agent_id, transfer_id = ticket.agent_id, ticket.transfer_id
    if ticket.action == "stage":
        if ticket.source_digest is None:
            raise CutoverConflictError("Staging claim has no sealed source digest")
        try:
            _ = await _dispatch_transfer(
                deps,
                "workspace_transfer_import",
                ticket.to_machine,
                WorkspaceTransferImportPayload(
                    agent_id=agent_id,
                    transfer_id=transfer_id,
                    bundle_bytes=0,
                    bundle_sha256=ticket.source_digest,
                ),
                timeout_s=_IMPORT_TIMEOUT_S,
                retries=_LONG_STEP_RETRIES,
            )
        except WorkspaceTransferBundleRequiredError:
            await _stage_source_export(deps, ticket)
        return
    if ticket.staging_digest is not None:
        return
    if not ticket.sealed or ticket.action == "seal":
        await asyncio.to_thread(_verify_reserved_idle_source, deps.db_pool, ticket)
        await _dispatch_transfer(
            deps,
            "workspace_transfer_seal",
            ticket.from_machine,
            WorkspaceTransferSealPayload(
                agent_id=agent_id, transfer_id=transfer_id, source=body.source
            ),
        )
    if not ticket.target_prepared or ticket.action == "prepare":
        await _dispatch_transfer(
            deps,
            "workspace_transfer_prepare",
            ticket.to_machine,
            WorkspaceTransferPreparePayload(agent_id=agent_id, transfer_id=transfer_id),
        )
    await _stage_source_export(deps, ticket)


async def _stage_source_export(deps: TransferDeps, ticket: TransferResult) -> None:
    agent_id, transfer_id = ticket.agent_id, ticket.transfer_id
    source_url = await asyncio.to_thread(_source_url, deps.db_pool, ticket.from_machine)
    bundle = await _fetch_source_export(
        source_url,
        WorkspaceExportRequest(agent_id=agent_id, transfer_id=transfer_id),
        gateway_auth_headers(deps.access),
        limits=deps.limits,
    )
    manifest, digest = await asyncio.to_thread(
        _decode_and_digest_bundle,
        bundle,
        agent_id=agent_id,
        transfer_id=transfer_id,
        limits=deps.limits,
    )
    if ticket.source_digest is not None and digest != ticket.source_digest:
        raise CutoverConflictError("Source export does not match the sealed digest")
    with deps.bundles.stage(transfer_id, bundle):
        raw = await _dispatch_transfer(
            deps,
            "workspace_transfer_import",
            ticket.to_machine,
            WorkspaceTransferImportPayload(
                agent_id=agent_id,
                transfer_id=transfer_id,
                bundle_path=f"/api/internal/agent-transfers/{transfer_id}/bundle",
                bundle_bytes=len(bundle),
                bundle_sha256=digest,
            ),
            timeout_s=_IMPORT_TIMEOUT_S,
            retries=_LONG_STEP_RETRIES,
        )
    imported = WorkspaceTransferImportResult.model_validate(raw)
    if (imported.files_transferred, imported.bytes_transferred) != (
        manifest.files_count,
        manifest.total_file_bytes,
    ):
        raise CutoverConflictError("Target staging counters disagree with the sealed source export")


def _read_current(
    pool: ConnectionSource,
    ticket: TransferResult,
) -> tuple[TransferResult, bool]:
    with write_transaction(pool) as conn:
        placement = lock_placement(conn, ticket.agent_id)
        result = require_result(conn, ticket.transfer_id, ticket.agent_id)
        return result, result.on_target(placement)


async def _complete_committed(
    deps: TransferDeps,
    ticket: TransferResult,
    body: TransferAgentRequest,
) -> TransferAgentResponse:
    ticket, current = await asyncio.to_thread(_read_current, deps.db_pool, ticket)
    receipt = ticket.response()
    if not current:
        return receipt
    payload = WorkspaceTransferPreparePayload(
        agent_id=ticket.agent_id, transfer_id=ticket.transfer_id
    )
    try:
        if not ticket.ready or ticket.action == "ready":
            if ticket.action != "ready":
                await _dispatch_transfer(
                    deps,
                    "workspace_transfer_promote",
                    ticket.to_machine,
                    payload,
                    timeout_s=_IMPORT_TIMEOUT_S,
                    retries=_LONG_STEP_RETRIES,
                )
            await _dispatch_transfer(deps, "workspace_transfer_ready", ticket.to_machine, payload)
        if not ticket.launched or ticket.action == "launch":
            await _dispatch_transfer(
                deps,
                "workspace_transfer_launch",
                ticket.to_machine,
                WorkspaceTransferLaunchPayload(
                    agent_id=ticket.agent_id,
                    transfer_id=ticket.transfer_id,
                    source=body.source,
                    prompt=compose_transfer_wake_message(
                        from_machine=ticket.from_machine,
                        to_machine=ticket.to_machine,
                        source=body.source,
                        message=body.message,
                        killed_shell_sessions=receipt.killed_shell_sessions,
                    ),
                ),
            )
    except HTTPException as exc:
        _, current = await asyncio.to_thread(_read_current, deps.db_pool, ticket)
        if current:
            if exc.status_code < 500:
                raise
            raise HTTPException(
                exc.status_code,
                f"Transfer {ticket.transfer_id} is committed: placement moved to "
                f"{ticket.to_machine!r}, but finishing it failed ({exc.detail}). "
                "Retry with the same operation key to finish it.",
            ) from exc
        return receipt
    if ticket.action == "finalize_source" or await _cleanup_best_effort(deps, ticket, "target"):
        await _cleanup_best_effort(deps, ticket, "source")
    return receipt


def recover_cutover_result(pool: ConnectionSource, ticket: TransferResult) -> TransferResult:
    """Serialize the abort decision against any in-flight placement commit on the primary."""
    return abort_or_read(pool, agent_id=ticket.agent_id, transfer_id=ticket.transfer_id)


async def _resolve_prepared(
    deps: TransferDeps,
    ticket: TransferResult,
    body: TransferAgentRequest,
    *,
    cutover_pool: ConnectionSource,
) -> TransferResult:
    try:
        await _prepare_cutover(deps, ticket, body)
        committed, event = await asyncio.to_thread(
            commit_cutover_blocking,
            cutover_pool,
            ticket=ticket,
            body=body,
        )
    except Exception as exc:
        try:
            result = await asyncio.to_thread(recover_cutover_result, deps.db_pool, ticket)
        except Exception as read_error:
            raise HTTPException(
                503,
                f"Transfer {ticket.transfer_id} is unresolved. Retry with the same operation key.",
            ) from read_error
        if result.state == "COMMITTED":
            return result
        if result.state == "ABORTED" and result.target_prepared:
            await _cleanup_best_effort(deps, result, "target")
        if isinstance(exc, WorkspaceTransferTooLargeError):
            raise HTTPException(413, str(exc)) from exc
        if isinstance(exc, (CutoverConflictError, WorkspaceTransferConflictError)):
            raise HTTPException(409, str(exc)) from exc
        if isinstance(exc, WorkspaceTransferCorruptError):
            raise HTTPException(502, str(exc)) from exc
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(
            503, f"Transfer {ticket.transfer_id} aborted before placement committed"
        ) from exc
    if event is not None:
        telemetry.emit_prepared(event)
        await publish_agent_updated(deps.bus, ticket.agent_id)
    return committed


# meiva:note
# Submission may ignore a running turn; execution always retains the ordinary settled-state gate.
async def precheck_agent_transfer(
    deps: TransferDeps,
    *,
    agent_id: int,
    body: TransferAgentRequest,
    allow_running: bool = False,
) -> TransferPlan:
    decision = await asyncio.to_thread(
        _precheck_blocking,
        deps.db_pool,
        agent_id,
        body.to_machine,
        allow_running=allow_running,
    )
    if isinstance(decision, TransferRefusal):
        raise HTTPException(decision.status_code, decision.detail)
    await validate_agent_transfer_harness(
        deps.db_pool,
        deps.ensure_harnesses,
        agent_id,
        Harness(decision.snapshot.harness),
        body.to_machine,
    )
    return decision


async def execute_agent_transfer(
    deps: TransferDeps,
    *,
    agent_id: int,
    body: TransferAgentRequest,
    principal: str,
    cutover_pool: ConnectionSource | None = None,
) -> TransferAgentResponse:
    operation = Operation.of(principal, agent_id, body)
    async with deps.bundles.operation(principal, operation.key):
        try:
            ticket = await asyncio.to_thread(operation.lookup, deps.db_pool)
            if ticket is None:
                try:
                    decision = await precheck_agent_transfer(deps, agent_id=agent_id, body=body)
                except HTTPException:
                    ticket = await asyncio.to_thread(operation.lookup, deps.db_pool)
                    if ticket is None:
                        raise
                else:
                    ticket = await asyncio.to_thread(
                        reserve_operation,
                        deps.db_pool,
                        operation,
                        agent_id=agent_id,
                        transfer_id=new_uuid(deps.rng).hex,
                        from_machine=decision.snapshot.from_machine,
                        to_machine=body.to_machine,
                        source_harness=decision.snapshot.harness,
                    )
        except TransferSchemaUnavailableError as exc:
            raise HTTPException(503, str(exc)) from exc
        except WorkspaceTransferConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        if ticket.state == "PREPARED":
            ticket = await _resolve_prepared(
                deps, ticket, body, cutover_pool=cutover_pool or deps.db_pool
            )
        if ticket.state == "ABORTED":
            if ticket.target_prepared:
                await _cleanup_best_effort(deps, ticket, "target")
            raise HTTPException(409, f"Transfer {ticket.transfer_id} was aborted")
        return await _complete_committed(deps, ticket, body)


def _principal(request: Request) -> str:
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, AuthPrincipal):
        raise HTTPException(403, "Transfer requires an authenticated principal")
    return f"{principal.kind}:{principal.subject}"


@router.get("/api/internal/agent-transfers/{transfer_id}/bundle", include_in_schema=False)
async def get_staged_transfer_bundle(
    transfer_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")],
    request: Request,
) -> Response:
    bundles = transfer_deps(request).bundles
    content = bundles.get(transfer_id)
    if content is None:
        raise HTTPException(404, "staged transfer bundle not found")
    return Response(content=content, media_type="application/octet-stream")


@router.post(
    "/api/agents/{agent_id}/transfer",
    response_model=TransferAgentResponse,
    description=(
        "Transfer a settled (`idling`) native Meiva or external-harness agent — "
        "including its workspace directory, harness session state, and central placement — "
        "to another live `agent-runner` machine. "
        "Running agents and agents with in-flight commands or uploads are refused with HTTP 409."
    ),
)
async def post_agent_transfer(
    agent_id: Annotated[int, Path(gt=0, lt=2**63)],
    body: TransferAgentRequest,
    request: Request,
    at: str | None = Query(default=None, include_in_schema=False),
) -> TransferAgentResponse | JSONResponse:
    deps = transfer_deps(request)
    principal = _principal(request)
    if at is None:
        return await execute_agent_transfer(deps, agent_id=agent_id, body=body, principal=principal)
    receipt = await schedule_transfer(
        request,
        agent_id,
        body,
        at,
        principal,
        precheck=lambda: precheck_agent_transfer(
            deps, agent_id=agent_id, body=body, allow_running=True
        ),
    )
    return JSONResponse(receipt)


@router.post("/api/agents/{agent_id}/transfer/scheduled-attempt", include_in_schema=False)
async def scheduled_transfer_attempt(
    agent_id: int, request: Request, body: TransferAgentRequest
) -> object:
    from gateway.agents.launch.scheduled_lifecycle import single_attempt

    async def execute() -> object:
        return await execute_agent_transfer(
            transfer_deps(request), agent_id=agent_id, body=body, principal=_principal(request)
        )

    return await single_attempt(
        request, agent_id, action="transfer", source=body.source, execute=execute
    )
