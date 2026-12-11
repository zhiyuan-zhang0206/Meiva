# meiva:note
# Runner-side operations for whole-agent cross-machine transfer:
# - `export_workspace_bundle`: serves `POST /workspace/export` on the source runner after verifying
#   Postgres placement and non-running fence state, durably fencing local persistent shells below
#   the snapshot `session_index`, and packing `<home>/workspaces/<agent_id>`.
# - `prepare_target_op`, `import_workspace_op`, `finalize_transfer_op`, `abort_transfer_op`: serve
#   the four `POST /ops` arms on target and source runners.
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Protocol
from uuid import UUID

import httpx
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from base import paths
from base.agents.birth.fork_source import LEGACY_PROVIDER_FORK_PREFIX
from base.agents.inbox.insert import emit_prepared_event, insert_inbound_message_in_transaction
from base.agents.inbox.wake import publish_inbound_wake
from base.agents.lifecycle import release_browser_pages
from base.agents.runtime_events.input_locations import (
    InputPublicationError,
    flush_transfer_input_locations,
)
from base.api_contracts.agent_contract import AgentStatus
from base.cluster.machine import GatewayAccess, gateway_api_base, gateway_auth_headers
from base.db import Database
from base.db.rows import query_one
from base.db.transaction import write_transaction
from base.events.live.bus import EventBus
from base.host.net.http_dial import get as http_get
from base.lm.harness.registry import FileSessionRegistry
from ops.agent_transfer.active_record import (
    active_record_move,
    discard_record_stage,
    finish_record_continuation,
    install_record_continuation,
    prepare_current_record,
)
from ops.agent_transfer.archive_io import (
    import_preparation_journal,
    pack_workspace,
    preflight_workspace_budget,
    prepare_target_workspace,
    retire_source_workspace,
)
from ops.agent_transfer.budget import WorkspaceTransferLimits, check_bundle_stream_size
from ops.agent_transfer.bundle_plan import decode_bundle, encode_bundle
from ops.agent_transfer.claims import TransferAction, action_claim
from ops.agent_transfer.errors import (
    WorkspaceTransferBundleRequiredError,
    WorkspaceTransferConflictError,
    WorkspaceTransferCorruptError,
)
from ops.agent_transfer.harness_transfer import (
    apply_harness_transfer,
    collect_harness_transfers,
    verify_target_harness_storage,
)
from ops.agent_transfer.history import (
    collect_historical_records,
    historical_sources,
    publish_historical_moves,
    read_historical_part,
    stage_historical_records,
    verify_staged_history,
)
from ops.agent_transfer.local_generation import LockedWorkspaceGeneration, lock_workspace_generation
from ops.agent_transfer.results import TransferResult, lock_placement, require_no_claim
from ops.cluster_status import ShellCleanup, agent_shell_sessions, kill_agent_shells, kill_shell
from ops.lifecycle.hosted_turn import (
    LocalAgentHost,
    TransferSourceDrainError,
    drain_transfer_source,
)
from ops.rpc_schemas.transfer import (
    HistoricalRecordMove,
    HistoryPartRequest,
    HistoryRepairTarget,
    TransferAgentResponse,
    WorkspaceBundleManifest,
    WorkspaceExportRequest,
    WorkspaceTransferAbortPayload,
    WorkspaceTransferAbortResult,
    WorkspaceTransferFinalizePayload,
    WorkspaceTransferFinalizeResult,
    WorkspaceTransferImportPayload,
    WorkspaceTransferImportResult,
    WorkspaceTransferLaunchPayload,
    WorkspaceTransferPreparePayload,
    WorkspaceTransferPrepareResult,
    WorkspaceTransferSealPayload,
)

_log = logging.getLogger(__name__)
_FETCH_TIMEOUT_S = 90.0
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class _FenceShells(Protocol):
    def __call__(self, agent_id: int, *, before_session_index: int, home: Path) -> ShellCleanup: ...


# meiva:note
# The `agents_meta` columns the export fence reads, named as the table names them.
@dataclass(frozen=True)
class _ExportFence:
    machine: str
    status: str
    harness: str
    session_index: int
    fork_harness: str | None


def _verify_export_fence(
    pool: ConnectionPool,
    request: WorkspaceExportRequest,
    *,
    local_machine: str,
) -> _ExportFence:
    with pool.connection() as conn:
        fence = query_one(
            conn,
            _ExportFence,
            "SELECT machine, status, harness, session_index, "
            "CASE WHEN to_jsonb(m)->>'fork_source_kind' = 'external' "
            "THEN to_jsonb(m)->>'fork_source_harness' "
            "WHEN starts_with(m.fork_source_checkpoint_id, %s) THEN "
            "  (SELECT harness FROM agent_harness_epochs WHERE agent_id=m.id AND seq=0) "
            "END AS fork_harness "
            "FROM agents_meta m WHERE id = %s",
            (LEGACY_PROVIDER_FORK_PREFIX, request.agent_id),
        )
        if fence is None:
            raise WorkspaceTransferConflictError(f"agent {request.agent_id} does not exist")
        if fence.machine != local_machine:
            raise WorkspaceTransferConflictError(
                f"agent {request.agent_id} is hosted on {fence.machine!r}, not {local_machine!r}"
            )
        if AgentStatus(fence.status) != AgentStatus.IDLING:
            raise WorkspaceTransferConflictError(
                f"agent {request.agent_id} status is {fence.status!r}; transfer requires 'idling'"
            )
        in_flight = conn.execute(
            "SELECT 1 FROM inbound_messages WHERE agent_id = %s "
            "AND kind = 'restart' AND status IN ('pending', 'claimed') LIMIT 1",
            (request.agent_id,),
        ).fetchone()
        if in_flight is not None:
            raise WorkspaceTransferConflictError(
                f"agent {request.agent_id} has an in-flight lifecycle command"
            )
        return fence


# meiva:note
# Verify the source reservation and idle status, measure the workspace against the transfer ceilings,
# fence local persistent shells, pack the workspace into a `MEIVA_WS_V1` bundle, and re-verify it.
#
# The measurement comes before the fence: a workspace over either ceiling is refused while the
# agent's shells are still alive and before a byte of it is read, so a refused export leaves the
# source exactly as it was. Export requires an acknowledged atomic allocation fence. A legacy
# daemon can accept delayed allocations after enumeration; retained TTL rows support eventual
# cleanup, so neither enumeration nor TTL retention proves the workspace is safe to copy.
def _pack_source_export(
    pool: ConnectionPool,
    request: WorkspaceExportRequest,
    *,
    local_machine: str,
    home: Path,
    limits: WorkspaceTransferLimits,
    fence_shells: _FenceShells,
) -> bytes:
    fence = _verify_export_fence(pool, request, local_machine=local_machine)
    if fence.fork_harness is not None:
        registry = FileSessionRegistry(paths.harness_sessions_dir(home=home))
        if registry.load(request.agent_id, harness=fence.fork_harness) is None:
            raise WorkspaceTransferConflictError(
                "An external fork must seal and bind its provider clone before transfer"
            )
    preflight_workspace_budget(paths.workspace_path(home, request.agent_id), limits=limits)
    cleanup = fence_shells(
        request.agent_id,
        before_session_index=fence.session_index,
        home=home,
    )
    if not cleanup.fenced:
        raise WorkspaceTransferConflictError(
            "Workspace export requires an atomic shell fence; "
            "the retained PTY daemon does not support it"
        )
    with pool.connection() as conn:
        sources = historical_sources(conn, request.agent_id, local_machine)
    harness_transfers, not_transferred = collect_harness_transfers(
        home=home,
        agent_id=request.agent_id,
        current_harness=fence.harness,
        indexed_history=frozenset((source.harness, source.session_id) for source in sources),
        indexed_active_claude=next(
            (source.session_id for source in sources if source.active_claude_epoch is not None),
            None,
        ),
    )
    if (
        fence.fork_harness is not None
        and not any(source.harness == fence.fork_harness for source in sources)
        and not any(
            transfer.harness == fence.fork_harness and transfer.files
            for transfer in harness_transfers
        )
    ):
        raise WorkspaceTransferConflictError(
            "An external fork transfer must carry its bound provider transcript"
        )
    history = collect_historical_records(sources)
    _manifest, stream = pack_workspace(
        home=home,
        agent_id=request.agent_id,
        transfer_id=request.transfer_id,
        source_machine=local_machine,
        killed_shell_sessions=cleanup.killed,
        limits=limits,
        harness_transfers=harness_transfers,
        harnesses_not_transferred=not_transferred,
        historical_records=history,
    )
    if _verify_export_fence(pool, request, local_machine=local_machine) != fence:
        raise WorkspaceTransferConflictError("Source shell cut changed during export")
    return stream


@dataclass(frozen=True)
class TransferRunner:
    pool: ConnectionPool
    machine: str
    home: Path

    @contextmanager
    def claim(
        self,
        payload: WorkspaceTransferPreparePayload
        | WorkspaceExportRequest
        | WorkspaceTransferImportPayload
        | WorkspaceTransferAbortPayload
        | WorkspaceTransferFinalizePayload,
        action: TransferAction,
    ) -> Generator[tuple[LockedWorkspaceGeneration, TransferResult]]:
        with (
            lock_workspace_generation(home=self.home, agent_id=payload.agent_id) as local,
            action_claim(
                self.pool,
                agent_id=payload.agent_id,
                transfer_id=payload.transfer_id,
                action=action,
                machine=self.machine,
                generation=local.generation(),
            ) as ticket,
        ):
            yield local, ticket


def seal_source_op(
    payload: WorkspaceTransferSealPayload,
    *,
    runner: TransferRunner,
    host: LocalAgentHost,
    host_pidfile: Path,
) -> None:
    with runner.claim(payload, "seal") as (_, ticket):
        if ticket.sealed:
            return
        drain = partial(
            drain_transfer_source, transfer_id=payload.transfer_id, host=host, pidfile=host_pidfile
        )
        try:
            asyncio.run(drain(payload.agent_id))
            if ticket.needs_seal:
                asyncio.run(release_browser_pages(payload.agent_id, home=runner.home))
        except TransferSourceDrainError as exc:
            raise WorkspaceTransferConflictError(str(exc)) from exc
        with write_transaction(runner.pool) as conn:
            placement = lock_placement(conn, payload.agent_id)
            if AgentStatus(placement.status) != AgentStatus.IDLING:
                raise WorkspaceTransferConflictError("source is still running after writer drain")
            conn.execute(
                "UPDATE runtime_transfer_results SET sealed = true WHERE transfer_id = %s",
                (payload.transfer_id,),
            )


def export_workspace_bundle(
    pool: ConnectionPool,
    request: WorkspaceExportRequest,
    *,
    local_machine: str,
    home: Path,
    limits: WorkspaceTransferLimits,
    fence_shells: _FenceShells = kill_agent_shells,
) -> bytes:
    if request.history_part is not None:
        with pool.connection() as conn:
            sources = historical_sources(conn, request.agent_id, local_machine)
        return read_historical_part(sources, request.history_part)
    if request.repair_history:
        return _export_history_repair(pool, request, machine=local_machine, limits=limits)
    runner = TransferRunner(pool, local_machine, home)
    with runner.claim(request, "export") as (local, ticket):
        if not ticket.sealed:
            raise WorkspaceTransferConflictError("Source writer drain has not been acknowledged")
        source_cut = _verify_export_fence(pool, request, local_machine=local_machine).session_index
        try:
            flush_transfer_input_locations(pool, agent_id=request.agent_id, machine=local_machine)
        except InputPublicationError as exc:
            raise WorkspaceTransferConflictError(str(exc)) from exc
        stream = local.read_export(ticket.transfer_id, limits=limits)
        if stream is None:
            if ticket.source_digest is not None:
                raise WorkspaceTransferConflictError("Immutable source export is missing")
            stream = _pack_source_export(
                pool,
                request,
                local_machine=local_machine,
                home=home,
                limits=limits,
                fence_shells=fence_shells,
            )
            local.save_export(ticket.transfer_id, stream)
        digest = hashlib.sha256(stream).hexdigest()
        if ticket.source_digest is not None and (
            ticket.source_digest != digest or ticket.source_cut != source_cut
        ):
            raise WorkspaceTransferConflictError("Immutable source export has changed")
        with write_transaction(pool) as conn:
            placement = lock_placement(conn, request.agent_id)
            if (
                not ticket.on_source(placement)
                or AgentStatus(placement.status) != AgentStatus.IDLING
                or placement.session_index != source_cut
            ):
                raise WorkspaceTransferConflictError("Source cut changed during export")
            if ticket.source_digest is None:
                _ = conn.execute(
                    "UPDATE runtime_transfer_results SET source_cut = %s, source_digest = %s "
                    "WHERE transfer_id = %s",
                    (source_cut, digest, ticket.transfer_id),
                )
        return stream


def prepare_target_op(
    payload: WorkspaceTransferPreparePayload,
    *,
    runner: TransferRunner,
) -> WorkspaceTransferPrepareResult:
    with runner.claim(payload, "prepare") as (local, ticket):
        ws_dir, had_existing = prepare_target_workspace(
            home=runner.home,
            agent_id=payload.agent_id,
            transfer_id=payload.transfer_id,
        )
        if ticket.target_prepared and had_existing != ticket.target_has_workspace:
            raise WorkspaceTransferConflictError("Target workspace presence changed after prepare")
        with write_transaction(runner.pool) as conn:
            lock_placement(conn, payload.agent_id)
            conn.execute(
                "UPDATE runtime_transfer_results SET target_prepared = true, "
                "expected_target_generation = %s, target_has_workspace = %s WHERE transfer_id = %s",
                (local.generation(), had_existing, ticket.transfer_id),
            )
        return WorkspaceTransferPrepareResult(
            machine=runner.machine,
            workspace_dir=str(ws_dir),
            had_existing_workspace=had_existing,
        )


def _fetch_bundle(
    payload: WorkspaceTransferImportPayload,
    access: GatewayAccess,
    limits: WorkspaceTransferLimits,
) -> bytes:
    if payload.bundle_path is None:
        raise WorkspaceTransferBundleRequiredError("Target staging requires the sealed bundle")
    check_bundle_stream_size(payload.bundle_bytes, limits=limits)
    expected_path = f"/api/internal/agent-transfers/{payload.transfer_id}/bundle"
    if payload.bundle_path != expected_path:
        raise WorkspaceTransferCorruptError("Bundle path does not match the transfer ticket")
    try:
        response = http_get(
            gateway_api_base(access.gateway_url) + expected_path,
            headers=gateway_auth_headers(access),
            timeout=_FETCH_TIMEOUT_S,
        )
    except httpx.RequestError as exc:
        raise WorkspaceTransferBundleRequiredError(
            "Gateway bundle download was interrupted"
        ) from exc
    if response.status_code == 404 or response.is_server_error:
        raise WorkspaceTransferBundleRequiredError("Gateway bundle is temporarily unavailable")
    _ = response.raise_for_status()
    bundle_bytes = response.content
    if len(bundle_bytes) != payload.bundle_bytes:
        raise WorkspaceTransferCorruptError(
            "Fetched bundle length does not match the source receipt"
        )
    return bundle_bytes


def _fetch_history_part(transfer_id: str, access: GatewayAccess, part: HistoryPartRequest) -> bytes:
    path = f"/api/internal/agent-transfers/{transfer_id}/history/{part.binding_id}/{part.kind}/{part.index}"
    try:
        response = http_get(
            gateway_api_base(access.gateway_url) + path,
            headers=gateway_auth_headers(access),
            timeout=_FETCH_TIMEOUT_S,
        )
    except httpx.RequestError as exc:
        raise WorkspaceTransferBundleRequiredError(
            "Historical part download was interrupted"
        ) from exc
    if response.status_code == 404 or response.is_server_error:
        raise WorkspaceTransferBundleRequiredError("Historical part is temporarily unavailable")
    if response.status_code != 200:
        raise WorkspaceTransferCorruptError("Historical part was rejected by the source")
    return response.content


def import_workspace_op(
    payload: WorkspaceTransferImportPayload,
    *,
    runner: TransferRunner,
    access: GatewayAccess,
    limits: WorkspaceTransferLimits,
) -> WorkspaceTransferImportResult:
    if payload.history_repair is not None:
        return _import_history_repair(
            payload, payload.history_repair, runner=runner, access=access, limits=limits
        )
    with runner.claim(payload, "stage") as (local, ticket):
        digest = payload.bundle_sha256
        if ticket.source_digest != digest or ticket.source_cut is None:
            raise WorkspaceTransferConflictError(
                "Bundle digest does not match the sealed source cut"
            )
        manifest = local.staged_manifest(ticket.transfer_id, digest=digest, limits=limits)
        if ticket.staging_digest == ticket.bound_staging_digest():
            verify_staged_history(runner.home, manifest, ticket.historical_moves())
            saved = ticket.response()
            return WorkspaceTransferImportResult(
                machine=runner.machine,
                workspace_dir=str(local.workspace),
                files_transferred=saved.files_transferred,
                bytes_transferred=saved.bytes_transferred,
            )
        if manifest is None:
            manifest = local.stage(
                ticket.transfer_id,
                _fetch_bundle(payload, access, limits),
                digest=digest,
                limits=limits,
            )
        for record in manifest.harness_transfers:
            verify_target_harness_storage(runner.home, record)
        if manifest.source_machine != ticket.from_machine:
            raise WorkspaceTransferCorruptError("Bundle has the wrong source machine")
        receipt = TransferAgentResponse(
            agent_id=ticket.agent_id,
            transfer_id=ticket.transfer_id,
            from_machine=ticket.from_machine,
            to_machine=ticket.to_machine,
            agent_status="idling",
            files_transferred=manifest.files_count,
            bytes_transferred=manifest.total_file_bytes,
            killed_shell_sessions=sorted(
                set(ticket.killed_shells + manifest.killed_shell_sessions)
            ),
            harnesses_not_transferred=manifest.harnesses_not_transferred,
        )
        moves = stage_historical_records(
            runner.home,
            payload.transfer_id,
            manifest.historical_records,
            lambda part: _fetch_history_part(payload.transfer_id, access, part),
        )
        moves = prepare_current_record(
            runner.pool, runner.home, payload.agent_id, moves, manifest.harness_transfers
        )
        if (current := active_record_move(moves)) is not None:
            install_record_continuation(
                current, ticket.transfer_id, provider_home=runner.home.parent
            )
        staged_receipt = receipt.model_dump(mode="json")
        staged_receipt["historical_moves"] = [move.model_dump(mode="json") for move in moves]
        with write_transaction(runner.pool) as conn:
            lock_placement(conn, payload.agent_id)
            conn.execute(
                "UPDATE runtime_transfer_results SET staging_digest = %s, receipt = %s, "
                "harnesses = %s WHERE transfer_id = %s",
                (
                    ticket.bound_staging_digest(),
                    Jsonb(staged_receipt),
                    [
                        record.harness
                        for record in manifest.harness_transfers
                        if not record.history_only
                    ],
                    ticket.transfer_id,
                ),
            )
        return WorkspaceTransferImportResult(
            machine=runner.machine,
            workspace_dir=str(local.workspace),
            files_transferred=receipt.files_transferred,
            bytes_transferred=receipt.bytes_transferred,
        )


def promote_workspace_op(
    payload: WorkspaceTransferPreparePayload,
    *,
    runner: TransferRunner,
    limits: WorkspaceTransferLimits,
) -> None:
    with runner.claim(payload, "promote") as (local, ticket):
        if local.is_ready(ticket.transfer_id, harnesses=ticket.harnesses):
            return
        if ticket.source_digest is None or ticket.staging_digest != ticket.bound_staging_digest():
            raise WorkspaceTransferConflictError("Committed transfer has no staging digest")
        if (
            local.generation() != ticket.transfer_id
            and (local.workspace.exists() or local.workspace.is_symlink())
            != ticket.target_has_workspace
        ):
            raise WorkspaceTransferConflictError("Target workspace presence changed after prepare")
        local.begin_promotion(
            ticket.transfer_id, expected_generation=ticket.expected_target_generation
        )
        manifest = local.promote(ticket.transfer_id, digest=ticket.source_digest, limits=limits)
        restored = local.restored_harnesses(ticket.transfer_id)
        for harness_transfer in manifest.harness_transfers:
            if harness_transfer.history_only:
                apply_harness_transfer(
                    home=runner.home,
                    payload=harness_transfer,
                    to_machine=runner.machine,
                    agent_id=payload.agent_id,
                )
            elif harness_transfer.harness not in restored:
                apply_harness_transfer(
                    home=runner.home,
                    payload=harness_transfer,
                    to_machine=runner.machine,
                    agent_id=payload.agent_id,
                )
                local.record_harness(ticket.transfer_id, harness_transfer.harness)
        import_preparation_journal(runner.home, manifest)
        if (current := active_record_move(ticket.historical_moves())) is not None:
            finish_record_continuation(current, ticket.transfer_id)
        local.mark_ready(ticket.transfer_id)


def ready_workspace_op(payload: WorkspaceTransferPreparePayload, *, runner: TransferRunner) -> None:
    with runner.claim(payload, "ready") as (local, ticket):
        if not local.is_ready(ticket.transfer_id, harnesses=ticket.harnesses):
            raise WorkspaceTransferConflictError("Target workspace is not locally ready")
        with write_transaction(runner.pool) as conn:
            lock_placement(conn, payload.agent_id)
            conn.execute(
                "UPDATE runtime_transfer_results SET ready = true WHERE transfer_id = %s",
                (ticket.transfer_id,),
            )


def launch_transfer_op(
    payload: WorkspaceTransferLaunchPayload,
    *,
    runner: TransferRunner,
    db: Database,
    bus: EventBus,
    prepare_external: Callable[[int], None],
) -> None:
    with runner.claim(payload, "launch") as (local, ticket):
        if not local.is_ready(ticket.transfer_id, harnesses=ticket.harnesses):
            raise WorkspaceTransferConflictError("Target workspace is not locally ready")
        if ticket.launched:
            return
        if ticket.source_harness != "meiva":
            prepare_external(payload.agent_id)

        with write_transaction(runner.pool) as conn, conn.cursor() as cur:
            placement = lock_placement(conn, payload.agent_id)
            if not ticket.on_target(placement):
                raise WorkspaceTransferConflictError("Target transfer placement changed")
            conn.execute(
                "UPDATE runtime_transfer_results SET launched = true WHERE transfer_id = %s",
                (ticket.transfer_id,),
            )
            inbound_id, event = insert_inbound_message_in_transaction(
                cur,
                payload.agent_id,
                payload.prompt,
                payload.source,
            )
        emit_prepared_event(event)
        publish_inbound_wake(db, bus, payload.agent_id, str(inbound_id))


def _cleanup_source_sessions_best_effort(
    agent_id: int, *, home: Path, carried_harnesses: list[str]
) -> None:
    try:
        for shell in agent_shell_sessions(agent_id, now=_EPOCH, home=home):
            kill_shell(agent_id, shell.id, home=home)
    except Exception:
        _log.warning(
            "post-transfer residual shell cleanup failed for agent %d", agent_id, exc_info=True
        )
    try:
        asyncio.run(release_browser_pages(agent_id, home=home))
    except Exception:
        _log.warning(
            "post-transfer browser page release failed for agent %d", agent_id, exc_info=True
        )
    try:
        FileSessionRegistry(paths.harness_sessions_dir(home=home)).delete_harnesses(
            agent_id, carried_harnesses
        )
    except Exception:
        _log.warning(
            "post-transfer harness session cleanup failed for agent %d", agent_id, exc_info=True
        )


def finalize_transfer_op(
    payload: WorkspaceTransferFinalizePayload,
    *,
    runner: TransferRunner,
) -> WorkspaceTransferFinalizeResult:
    action = "finalize_source" if payload.role == "source" else "finalize_target"
    with runner.claim(payload, action) as (local, ticket):
        if payload.role == "target":
            cleaned = local.finish_target(ticket.transfer_id)
        else:
            cleaned = retire_source_workspace(
                home=runner.home,
                agent_id=payload.agent_id,
                transfer_id=ticket.transfer_id,
            )
            _cleanup_source_sessions_best_effort(
                payload.agent_id,
                home=runner.home,
                carried_harnesses=ticket.harnesses,
            )
            local.finish_source(ticket.transfer_id)
        return WorkspaceTransferFinalizeResult(machine=runner.machine, cleaned=cleaned)


def abort_transfer_op(
    payload: WorkspaceTransferAbortPayload,
    *,
    runner: TransferRunner,
    limits: WorkspaceTransferLimits,
) -> WorkspaceTransferAbortResult:
    with runner.claim(payload, "abort") as (local, ticket):
        if ticket.source_digest is not None:
            manifest = local.staged_manifest(
                ticket.transfer_id, digest=ticket.source_digest, limits=limits
            )
            if manifest is not None:
                discard_record_stage(runner.home, manifest)
        local.abort(ticket.transfer_id)
    return WorkspaceTransferAbortResult(machine=runner.machine, restored_previous=False)


def _export_history_repair(
    pool: ConnectionPool,
    request: WorkspaceExportRequest,
    *,
    machine: str,
    limits: WorkspaceTransferLimits,
) -> bytes:
    with pool.connection() as conn:
        if (
            conn.execute(
                "SELECT 1 FROM agents_meta WHERE id=%s AND machine<>%s",
                (request.agent_id, machine),
            ).fetchone()
            is None
        ):
            raise WorkspaceTransferConflictError("History repair requires a former source machine")
        sources = historical_sources(conn, request.agent_id, machine)
    snapshots = collect_historical_records(sources)
    manifest = WorkspaceBundleManifest(
        agent_id=request.agent_id,
        transfer_id=request.transfer_id,
        source_machine=machine,
        entries=[],
        files_count=0,
        total_file_bytes=0,
        tar_bytes=0,
        tar_sha256=hashlib.sha256(b"").hexdigest(),
        historical_records=snapshots,
    )
    return encode_bundle(manifest, b"", limits=limits)


def _import_history_repair(
    payload: WorkspaceTransferImportPayload,
    repair: HistoryRepairTarget,
    *,
    runner: TransferRunner,
    access: GatewayAccess,
    limits: WorkspaceTransferLimits,
) -> WorkspaceTransferImportResult:
    bundle = _fetch_bundle(payload, access, limits)
    if hashlib.sha256(bundle).hexdigest() != payload.bundle_sha256:
        raise WorkspaceTransferCorruptError("History repair bundle digest changed")
    manifest, tar = decode_bundle(
        bundle,
        expected_agent_id=payload.agent_id,
        expected_transfer_id=payload.transfer_id,
        limits=limits,
    )
    if (
        manifest.source_machine != repair.from_machine
        or repair.from_machine == runner.machine
        or tar
        or manifest.entries
        or manifest.harness_transfers
        or manifest.preparation_journal
    ):
        raise WorkspaceTransferCorruptError("History repair bundle has unexpected content")
    with lock_workspace_generation(home=runner.home, agent_id=payload.agent_id) as local:
        with runner.pool.connection() as conn:
            sources = historical_sources(conn, payload.agent_id, repair.from_machine)
        moved = []
        if sources:
            if sources != [snapshot.source for snapshot in manifest.historical_records]:
                raise WorkspaceTransferConflictError(
                    "Historical record bindings changed during copy"
                )
            moves = stage_historical_records(
                runner.home,
                payload.transfer_id,
                manifest.historical_records,
                lambda part: _fetch_history_part(payload.transfer_id, access, part),
            )
            moves = prepare_current_record(runner.pool, runner.home, payload.agent_id, moves, None)
            moved = _publish_history_repair(runner, payload.agent_id, repair, moves)
        return WorkspaceTransferImportResult(
            machine=runner.machine,
            workspace_dir=str(local.workspace),
            files_transferred=0,
            bytes_transferred=0,
            historical_bindings=moved,
        )


def _publish_history_repair(
    runner: TransferRunner,
    agent_id: int,
    repair: HistoryRepairTarget,
    moves: list[HistoricalRecordMove],
) -> list[UUID]:
    with write_transaction(runner.pool) as conn:
        placement = lock_placement(conn, agent_id)
        if (
            placement.machine != runner.machine
            or placement.transfer_revision != repair.placement_revision
        ):
            raise WorkspaceTransferConflictError("Agent placement changed during history repair")
        require_no_claim(conn, agent_id)
        if active_record_move(moves) is not None and placement.status != AgentStatus.IDLING:
            raise WorkspaceTransferConflictError("Active record repair requires an idle agent")
        if (
            conn.execute(
                "SELECT 1 FROM runtime_transfer_results WHERE agent_id=%s AND state='PREPARED'",
                (agent_id,),
            ).fetchone()
            is not None
        ):
            raise WorkspaceTransferConflictError("Agent transfer is in progress")
        return publish_historical_moves(
            conn,
            agent_id=agent_id,
            from_machine=repair.from_machine,
            to_machine=runner.machine,
            moves=moves,
        )
