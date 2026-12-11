# meiva:note
# Config and inventory read-modify-write operations share a thread lock so simultaneous workers cannot overwrite one another's fields or secrets. An event-loop lock cannot serialize these worker threads. This lock is process-local; the runtime config owner retains cross-process file locking. Blocking operations use the daemon-owned executor.
from __future__ import annotations

import asyncio
import threading
from collections.abc import Mapping
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal

from psycopg_pool import AsyncConnectionPool, ConnectionPool

from base.agents.history.runtime_locators import RECORD_BODY_CAPABILITY, RECORD_BODY_WIRE_VERSION
from base.agents.observation.shell_counts import write_shell_counts_sync
from base.agents.to_user import ToUserLimits, ToUserReadRequest, read_ongoing
from base.agents.to_user.limits import to_user_limits_from_read_model
from base.api_contracts.agent_contract import ShellKillMode
from base.cluster.machine import MachineIdentityReader
from base.config.service_read import ConfigAuthority
from base.daemon.endpoints import ServiceEndpoint
from base.db import Database
from base.events.live.announce import publish_agent_updated_sync
from base.events.live.bus import EventBus
from base.host.system.hostport import Host
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.record_file import UnreadRows
from base.lm.harness.wiring import fork_source_available
from base.native_process.loaded_commit import LoadedCommit
from base.paths import harness_sessions_dir
from ops import host_config, inventory
from ops.agent_transfer import WorkspaceTransferLimits
from ops.agent_transfer.limits import workspace_transfer_limits_from_read_model
from ops.agent_transfer.operations import TransferRunner
from ops.cluster import operations as cluster
from ops.harness_timeline import read_harness_body_batch, read_harness_timeline
from ops.rpc_schemas import (
    AgentSkillViewPayload,
    ConfigAuditReadPayload,
    ConfigWritePayload,
    ForkLocatorRequest,
    ForkLocatorResult,
    HarnessTimelineReadRequest,
    InventoryWritePayload,
    OpStatus,
    ShellCapturePayload,
    ShellKillPayload,
    ShellProbePayload,
)
from ops.to_user import owned_workspace, read_failure_payload, read_to_user
from ops.upload_delivery import ReceiverConfig, copy_batch
from services.agent_runner.agent_ops.ops_plan import unknown_kind

_state_write_lock = threading.Lock()


def _read_panel_document(
    kind: Literal["to_user_read", "ongoing_read"],
    request: ToUserReadRequest,
    *,
    pool: ConnectionPool,
    machine: str,
    home: Path,
    limits: ToUserLimits,
) -> tuple[OpStatus, dict[str, object]]:
    try:
        if kind == "ongoing_read":
            workspace = owned_workspace(pool, request.agent_id, machine, home=home)
            document = read_ongoing(workspace, limits=limits)
        else:
            document = read_to_user(
                pool, request.agent_id, machine, files=request.files, home=home, limits=limits
            )
    except (OSError, ValueError) as exc:
        # meiva:note
        # The failure's class is what the gateway turns into the panel's words.
        # meiva:link gateway/agents/docs/to-user-read-failures.md
        return OpStatus.FAILED, read_failure_payload(exc)
    return OpStatus.COMPLETED, document.model_dump(mode="json")


async def _prepare_transferred_external(
    db: Database, home: Path, machine: str, agent_id: int
) -> None:
    from agent.preparation.external import install_frozen_seed
    from agent.runtime.native.legacy_checkpoint import read_frozen_seed
    from ops.agent_transfer import WorkspaceTransferConflictError

    try:
        async with (
            db.async_pool(AsyncConnectionPool, min_size=0, max_size=1, timeout=5) as pool,
            pool.connection() as conn,
        ):
            frozen = await read_frozen_seed(conn, home, agent_id, transfer_target=machine)
            if frozen is not None:
                _ = await install_frozen_seed(conn, frozen)
    except (TypeError, ValueError) as exc:
        raise WorkspaceTransferConflictError(
            f"agent {agent_id} requires verified preparation before launch: {exc}"
        ) from exc


def _prepare_transferred_external_sync(
    db: Database, home: Path, machine: str, agent_id: int
) -> None:
    asyncio.run(_prepare_transferred_external(db, home, machine, agent_id))


def dispatch_sync(
    kind: str,
    payload: dict[str, object],
    *,
    pool: ConnectionPool | None,
    db: Database,
    bus: EventBus,
    authority: ConfigAuthority,
    image: LoadedCommit,
    local_machine: MachineIdentityReader,
    host: Host,
    home: Path,
    receiver: ReceiverConfig,
    agent_host: ServiceEndpoint,
    unread: UnreadRows,
    now: datetime,
) -> tuple[OpStatus, dict[str, object]]:

    match kind:
        case "to_user_read" | "ongoing_read":
            if pool is None:
                raise RuntimeError("Workspace document reads require the native DB pool")
            return _read_panel_document(
                kind,
                ToUserReadRequest.model_validate(payload),
                pool=pool,
                machine=local_machine.name(),
                home=home,
                limits=to_user_limits_from_read_model(authority),
            )
        case "upload-receive-v2":
            return _upload_arm(payload, pool, receiver=receiver)
        case "status_probe":
            return OpStatus.COMPLETED, _status_result(
                payload,
                db,
                pool,
                image=image,
                local_machine=local_machine,
                home=home,
                agent_host=agent_host,
                host=host,
            )
        case "config_read":
            return OpStatus.COMPLETED, host_config.config_read_op(
                authority=authority, local_machine=local_machine.name(), host=host, home=home
            ).model_dump(mode="json")
        case "config_audit_read":
            ca = ConfigAuditReadPayload.model_validate(payload)
            return OpStatus.COMPLETED, host_config.config_audit_read_op(
                ca.last, local_machine=local_machine.name()
            ).model_dump(mode="json")
        case "config_write":
            cw = ConfigWritePayload.model_validate(payload)
            with _state_write_lock:
                return OpStatus.COMPLETED, host_config.config_write_op(
                    cw.overrides,
                    authority=authority,
                    local=cw.local,
                    actor=cw.actor,
                    trace_id=cw.trace_id,
                    local_machine=local_machine.name(),
                    host=host,
                    home=home,
                    now=lambda: now,
                ).model_dump(mode="json")
        case "inventory_read":
            return OpStatus.COMPLETED, inventory.inventory_read_op(
                local_machine=local_machine, host=host, home=home
            ).model_dump(mode="json")
        case "inventory_write":
            iw = InventoryWritePayload.model_validate(payload)
            with _state_write_lock:
                return OpStatus.COMPLETED, inventory.inventory_write_op(
                    iw.plugins, iw.mcp_servers, local_machine=local_machine, host=host, home=home
                ).model_dump(mode="json")
        case "harness_probe":
            return OpStatus.COMPLETED, cluster.harness_probe_op(
                local_machine.name(), now=now, environ=host.environ
            ).model_dump(mode="json")
        case (
            "shell_probe"
            | "shell_counts"
            | "shell_kill"
            | "shell_capture"
            | "schedule_capture"
            | "agent_skill_view"
            | "harness_fork_locator"
            | "harness_timeline_read"
        ):
            return OpStatus.COMPLETED, _agent_arm(
                kind,
                payload,
                pool,
                bus=bus,
                home=home,
                now=now,
                environ=host.environ,
                local_machine=local_machine,
                unread=unread,
            )
        case (
            "workspace_transfer_seal"
            | "workspace_transfer_prepare"
            | "workspace_transfer_import"
            | "workspace_transfer_promote"
            | "workspace_transfer_ready"
            | "workspace_transfer_launch"
            | "workspace_transfer_finalize"
            | "workspace_transfer_abort"
        ):
            if pool is None:
                raise RuntimeError("Workspace transfers require the native DB pool")
            return _transfer_arm(
                kind,
                payload,
                runner=TransferRunner(pool, local_machine.name(), home),
                db=db,
                bus=bus,
                agent_host=agent_host,
                receiver=receiver,
                limits=workspace_transfer_limits_from_read_model(authority),
            )
        case _:
            return unknown_kind(kind)


def _status_result(
    payload: dict[str, object],
    db: Database,
    pool: ConnectionPool | None,
    *,
    image: LoadedCommit,
    local_machine: MachineIdentityReader,
    home: Path,
    agent_host: ServiceEndpoint,
    host: Host,
) -> dict[str, object]:
    if payload == {RECORD_BODY_CAPABILITY: True}:
        versions = [RECORD_BODY_WIRE_VERSION] if "agent-runner" in local_machine.role() else []
        return {RECORD_BODY_CAPABILITY: versions}
    return cluster.cluster_status_op(
        db,
        pool,
        image=image,
        local_machine=local_machine,
        home=home,
        agent_host_pidfile=agent_host.pidfile,
        host=host,
    ).model_dump(mode="json")


def _timeline_result(
    payload: dict[str, object],
    pool: ConnectionPool | None,
    *,
    home: Path,
    environ: Mapping[str, str],
    unread: UnreadRows,
    local_machine: MachineIdentityReader,
) -> dict[str, object]:
    if pool is None:
        raise RuntimeError("Reading a harness timeline requires the native DB pool")
    request = HarnessTimelineReadRequest.model_validate(payload)
    if request.body_batch is not None:
        return read_harness_body_batch(
            request,
            pool=pool,
            home=home,
            environ=environ,
            unread=unread,
            machine=local_machine.name(),
        ).model_dump(mode="json")
    return read_harness_timeline(
        request,
        pool=pool,
        home=home,
        environ=environ,
        unread=unread,
        machine=local_machine.name(),
    ).model_dump(mode="json")


def _agent_arm(
    kind: str,
    payload: dict[str, object],
    pool: ConnectionPool | None,
    *,
    bus: EventBus,
    home: Path,
    now: datetime,
    environ: Mapping[str, str],
    local_machine: MachineIdentityReader,
    unread: UnreadRows,
) -> dict[str, object]:

    match kind:
        case "shell_counts":
            return cluster.shell_counts_op(home=home, machine=local_machine.name()).model_dump(
                mode="json"
            )
        case "shell_probe":
            sp = ShellProbePayload.model_validate(payload)
            return cluster.shell_probe_op(sp.agent_id, home=home, now=now).model_dump(mode="json")
        case "shell_kill":
            sk = ShellKillPayload.model_validate(payload)
            result = cluster.shell_kill_op(sk.agent_id, sk.session_id, home=home)
            if result.mode is ShellKillMode.KILLED:
                machine = local_machine.name()
                counts = cluster.shell_counts_op(home=home, machine=machine).counts
                _ = write_shell_counts_sync(bus, machine, counts)
                publish_agent_updated_sync(bus, sk.agent_id)
            return result.model_dump(mode="json")
        case "agent_skill_view":
            asv = AgentSkillViewPayload.model_validate(payload)
            if pool is None:
                raise RuntimeError("agent skill view requires the native DB pool")
            return cluster.agent_skill_view_op(
                asv.agent_id, pool, home=home, environ=environ
            ).model_dump(mode="json")
        case "harness_fork_locator":
            source = ForkLocatorRequest.model_validate(payload)
            record = FileSessionRegistry(harness_sessions_dir(home=home)).load(
                source.agent_id, harness=source.harness
            )
            locator = (
                record.session_id
                if record is not None and fork_source_available(record, environ)
                else None
            )
            result = ForkLocatorResult(locator=locator)
            return result.model_dump(mode="json")
        case "harness_timeline_read":
            return _timeline_result(
                payload,
                pool,
                home=home,
                environ=environ,
                unread=unread,
                local_machine=local_machine,
            )
        case "shell_capture":
            sc = ShellCapturePayload.model_validate(payload)
            return cluster.shell_capture_op(
                sc.agent_id, sc.session_id, sc.lines, home=home, now=now
            ).model_dump(mode="json")
        case "schedule_capture":
            from ops.rpc_schemas import ScheduleCapturePayload

            scp = ScheduleCapturePayload.model_validate(payload)
            return cluster.schedule_capture_op(
                scp.schedule_id,
                scp.lines,
                home=home,
                owner_agent_id=scp.owner_agent_id,
            ).model_dump(mode="json")
        case _:
            raise ValueError(f"not an agent arm: {kind!r}")


def _upload_arm(
    payload: dict[str, object], pool: ConnectionPool | None, *, receiver: ReceiverConfig
) -> tuple[OpStatus, dict[str, object]]:

    from httpx import HTTPStatusError

    from base.agents.upload_delivery.models import (
        ReceiveRequest,
        UploadDeliveryConflictError,
        UploadQuotaExceededError,
    )

    if pool is None:
        raise RuntimeError("immutable upload receiver requires the native DB pool")
    request = ReceiveRequest.model_validate(payload)
    try:
        return OpStatus.COMPLETED, copy_batch(pool, request, receiver).model_dump(mode="json")
    except HTTPStatusError as exc:
        if exc.response.status_code in {401, 403, 404, 409}:
            return OpStatus.FAILED, {
                "error": "source object unavailable",
                "reason": "upload-source-unavailable-v1",
            }
        raise
    except UploadDeliveryConflictError:
        return OpStatus.FAILED, {
            "error": "immutable copy conflict",
            "reason": "upload-copy-conflict-v1",
        }
    except UploadQuotaExceededError:
        return OpStatus.FAILED, {
            "error": "native quota exceeded",
            "reason": "upload-copy-quota-v1",
        }


def _transfer_arm(
    kind: str,
    payload: dict[str, object],
    *,
    runner: TransferRunner,
    db: Database,
    bus: EventBus,
    agent_host: ServiceEndpoint,
    receiver: ReceiverConfig,
    limits: WorkspaceTransferLimits,
) -> tuple[OpStatus, dict[str, object]]:
    from httpx import HTTPStatusError

    from ops.agent_transfer import WorkspaceTransferError
    from ops.agent_transfer.operations import (
        abort_transfer_op,
        finalize_transfer_op,
        import_workspace_op,
        launch_transfer_op,
        prepare_target_op,
        promote_workspace_op,
        ready_workspace_op,
        seal_source_op,
    )
    from ops.lifecycle import local_agent_host
    from ops.rpc_schemas.transfer import (
        WorkspaceTransferAbortPayload,
        WorkspaceTransferFinalizePayload,
        WorkspaceTransferImportPayload,
        WorkspaceTransferLaunchPayload,
        WorkspaceTransferPreparePayload,
        WorkspaceTransferSealPayload,
    )

    try:
        match kind:
            case "workspace_transfer_seal":
                seal_source_op(
                    WorkspaceTransferSealPayload.model_validate(payload),
                    runner=runner,
                    host=local_agent_host(runner.home, health_port=agent_host.health_port),
                    host_pidfile=agent_host.pidfile,
                )
                return OpStatus.COMPLETED, {}
            case "workspace_transfer_prepare":
                prep = WorkspaceTransferPreparePayload.model_validate(payload)
                return OpStatus.COMPLETED, prepare_target_op(prep, runner=runner).model_dump(
                    mode="json"
                )
            case "workspace_transfer_import":
                imp = WorkspaceTransferImportPayload.model_validate(payload)
                return OpStatus.COMPLETED, import_workspace_op(
                    imp,
                    runner=runner,
                    access=receiver.access,
                    limits=limits,
                ).model_dump(mode="json")
            case "workspace_transfer_promote":
                promote_workspace_op(
                    WorkspaceTransferPreparePayload.model_validate(payload),
                    runner=runner,
                    limits=limits,
                )
                return OpStatus.COMPLETED, {}
            case "workspace_transfer_ready":
                ready_workspace_op(
                    WorkspaceTransferPreparePayload.model_validate(payload), runner=runner
                )
                return OpStatus.COMPLETED, {}
            case "workspace_transfer_launch":
                launch_transfer_op(
                    WorkspaceTransferLaunchPayload.model_validate(payload),
                    runner=runner,
                    db=db,
                    bus=bus,
                    prepare_external=partial(
                        _prepare_transferred_external_sync, db, runner.home, runner.machine
                    ),
                )
                return OpStatus.COMPLETED, {}
            case "workspace_transfer_finalize":
                fin = WorkspaceTransferFinalizePayload.model_validate(payload)
                return OpStatus.COMPLETED, finalize_transfer_op(fin, runner=runner).model_dump(
                    mode="json"
                )
            case "workspace_transfer_abort":
                abt = WorkspaceTransferAbortPayload.model_validate(payload)
                return OpStatus.COMPLETED, abort_transfer_op(
                    abt, runner=runner, limits=limits
                ).model_dump(mode="json")
            case _:
                raise ValueError(f"not a transfer arm: {kind!r}")
    except HTTPStatusError as exc:
        if exc.response.status_code in {401, 403, 404, 409, 413}:
            return OpStatus.FAILED, {
                "error": f"gateway bundle fetch returned HTTP {exc.response.status_code}",
                "reason": "transfer_bundle_unavailable",
            }
        raise
    except WorkspaceTransferError as exc:
        return OpStatus.FAILED, {
            "error": str(exc),
            "reason": exc.reason,
        }
