import asyncio
import hashlib
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Request

from base.clock.ids import new_uuid
from base.cluster.machine import gateway_auth_headers
from base.db.rows import query_one
from base.db.transaction import ConnectionSource
from gateway.agents.transfer.bundle_store import HistoricalSource
from gateway.agents.transfer.dependencies import TransferDeps, transfer_deps, transfer_principal
from gateway.agents.transfer.transport import (
    dispatch_transfer,
    fetch_source_export,
    import_timeout_for_history,
    source_url,
)
from ops.agent_transfer import WorkspaceTransferTooLargeError, decode_bundle
from ops.agent_transfer.history import historical_sources
from ops.rpc_schemas.transfer import (
    HistoryRepairRequest,
    HistoryRepairResult,
    HistoryRepairTarget,
    WorkspaceExportRequest,
    WorkspaceTransferImportPayload,
    WorkspaceTransferImportResult,
)

router = APIRouter()


@dataclass(frozen=True)
class _HistoryRepairPlacement:
    machine: str
    transfer_revision: int


def _history_repair_plan(
    pool: ConnectionSource, agent_id: int, from_machine: str
) -> tuple[_HistoryRepairPlacement, list[UUID]]:
    with pool.connection() as conn:
        placement = query_one(
            conn,
            _HistoryRepairPlacement,
            "SELECT machine, transfer_revision FROM agents_meta WHERE id=%s",
            (agent_id,),
        )
        if placement is None:
            raise HTTPException(404, f"Agent {agent_id} does not exist")
        if placement.machine == from_machine:
            raise HTTPException(
                409, "History repair requires a source outside the current placement"
            )
        sources = historical_sources(conn, agent_id, from_machine)
    return placement, [source.binding_id for source in sources]


@router.post(
    "/api/agents/{agent_id}/transfer/repair-history",
    include_in_schema=False,
)
async def repair_agent_history(
    agent_id: Annotated[int, Path(gt=0, lt=2**63)],
    body: HistoryRepairRequest,
    request: Request,
) -> HistoryRepairResult:
    _ = transfer_principal(request)
    return await execute_history_repair(transfer_deps(request), agent_id=agent_id, body=body)


async def execute_history_repair(
    deps: TransferDeps, *, agent_id: int, body: HistoryRepairRequest
) -> HistoryRepairResult:
    placement, bindings = await asyncio.to_thread(
        _history_repair_plan, deps.db_pool, agent_id, body.from_machine
    )
    if not body.dry_run and bindings:
        bindings = await _copy_history(deps, agent_id, body.from_machine, placement)
    return HistoryRepairResult(
        from_machine=body.from_machine,
        to_machine=placement.machine,
        bindings=bindings,
        dry_run=body.dry_run,
    )


async def _copy_history(
    deps: TransferDeps, agent_id: int, source: str, placement: _HistoryRepairPlacement
) -> list[UUID]:
    url = await asyncio.to_thread(source_url, deps.db_pool, source)
    transfer_id = new_uuid(deps.rng).hex
    try:
        bundle = await fetch_source_export(
            url,
            WorkspaceExportRequest(agent_id=agent_id, transfer_id=transfer_id, repair_history=True),
            gateway_auth_headers(deps.access),
            limits=deps.limits,
        )
    except WorkspaceTransferTooLargeError as exc:
        raise HTTPException(413, str(exc)) from exc
    manifest, _tar = await asyncio.to_thread(
        decode_bundle,
        bundle,
        expected_agent_id=agent_id,
        expected_transfer_id=transfer_id,
        limits=deps.limits,
    )
    history = HistoricalSource(agent_id, url, tuple(manifest.historical_records))
    with deps.bundles.stage(transfer_id, bundle, history=history):
        result = await dispatch_transfer(
            deps,
            "workspace_transfer_import",
            placement.machine,
            WorkspaceTransferImportPayload(
                agent_id=agent_id,
                transfer_id=transfer_id,
                bundle_path=f"/api/internal/agent-transfers/{transfer_id}/bundle",
                bundle_bytes=len(bundle),
                bundle_sha256=hashlib.sha256(bundle).hexdigest(),
                history_repair=HistoryRepairTarget(
                    from_machine=source,
                    placement_revision=placement.transfer_revision,
                ),
            ),
            timeout_s=import_timeout_for_history(manifest.historical_records),
        )
    return WorkspaceTransferImportResult.model_validate(result).historical_bindings
