import httpx
from fastapi import HTTPException
from pydantic import BaseModel

from base.db.transaction import ConnectionSource
from gateway.agents.transfer.dependencies import TransferDeps
from ops.agent_transfer import (
    WorkspaceTransferBundleRequiredError,
    WorkspaceTransferLimits,
    check_bundle_stream_size,
)
from ops.cluster.rpc import ClusterOpFailed, ClusterOpUnreachable
from ops.rpc_schemas import OpKind, WorkspaceExportRequest
from ops.rpc_schemas.transfer import (
    HISTORY_PART_BYTES,
    HistoricalRecordSnapshot,
    HistoryPartRequest,
)

_PREPARE_TIMEOUT_S = 15.0
_EXPORT_TIMEOUT_S = 90.0
IMPORT_TIMEOUT_S = 90.0


def import_timeout_for_history(records: list[HistoricalRecordSnapshot]) -> float:
    total = sum(file.size for record in records for file in record.files.values())
    return IMPORT_TIMEOUT_S + total / HISTORY_PART_BYTES


def source_url(pool: ConnectionSource, machine: str) -> str:
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT gateway_url FROM machines WHERE name=%s AND stopped_at IS NULL",
            (machine,),
        ).fetchone()
    if row is None or not isinstance(row[0], str) or not row[0]:
        raise HTTPException(503, f"Source machine {machine!r} has no reachable ops URL")
    return row[0]


async def fetch_source_export(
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


async def fetch_source_history_part(
    source_ops_url: str,
    agent_id: int,
    transfer_id: str,
    part: HistoryPartRequest,
    headers: dict[str, str],
) -> bytes:
    request = WorkspaceExportRequest(agent_id=agent_id, transfer_id=transfer_id, history_part=part)
    url = f"{source_ops_url.rstrip('/')}/workspace/export"
    try:
        async with (
            httpx.AsyncClient(
                timeout=httpx.Timeout(_EXPORT_TIMEOUT_S, connect=5.0), trust_env=False
            ) as client,
            client.stream(
                "POST", url, json=request.model_dump(mode="json"), headers=headers
            ) as response,
        ):
            if response.status_code != 200:
                status = response.status_code if response.status_code in (409, 413, 422) else 503
                raise HTTPException(status, "Source could not supply the requested historical part")
            buf = bytearray()
            async for chunk in response.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > part.size:
                    raise HTTPException(502, "Source returned too many historical part bytes")
            if len(buf) != part.size:
                raise HTTPException(502, "Source returned an incomplete historical part")
            return bytes(buf)
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Source historical part download was interrupted") from exc


async def dispatch_transfer(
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
