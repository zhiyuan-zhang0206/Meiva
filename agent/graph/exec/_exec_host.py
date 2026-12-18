# meiva:note
# The submitter's half of one `execute_code` run. The Execution Host (`meiva_exec`) owns the
# process: spawn, the 50 ms poll, cancel > deadline > exit, the signal escalation, the group kill,
# the reap, the output drain and the editable-install guard. This side owns the rest: the request
# file it writes and the result file it reads and deletes, the child's environment, the bounded
# output it accumulates from `output` frames, and the mapping of `exited` and the envelope onto
# the `ExecResult` sum type (`result_from_payload`). The exec node's outer shield bounds the
# whole call.
# meiva:link agent/graph/exec/docs/exec.md

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from agent.execution.protocol import (
    ExecLaunch,
    ResultPayload,
    make_request_path,
    make_result_path,
    prune_stale,
    read_result,
    write_request,
)
from base.agents.context import MeivaContext
from base.agents.context.browser_identity import BROWSER_CALLER_ENV
from base.agents.sdk.operation_ids import ExecutionIdentity
from base.telemetry.host_telemetry import resolve_otel_endpoint
from base.telemetry.tracing import exec_trace_environment
from meiva_exec.client import ExecRunner
from meiva_exec.protocol import Exited, KilledBy, Run, StartErrorKind

from ._child_boundary import (
    ParentFacts,
    payload_without_envelope,
    plan_child_launch,
    result_from_payload,
)
from ._guard import inspection_refusal, violation_refusal
from ._result import ExecChildError, ExecCrashed, ExecResult
from ._stream import StreamingTextIO


@dataclass(frozen=True)
class RunIds:
    unit: UUID
    request: UUID
    result: UUID


# meiva:note
# The child's result envelope as `(payload, error)`. A missing envelope has no payload and no
# error unless the exit code explains it (`payload_without_envelope`): the caller classifies
# from `killed_by` (SIGKILL, watchdog, the agent's own os._exit). A malformed envelope (version
# drift, unknown kind, oversized) is a protocol violation, so it comes back as an `error` string
# and the caller surfaces a crash outcome instead of guessing "done".
def read_result_envelope(
    result_path: Path, returncode: int | None
) -> tuple[ResultPayload | None, str | None]:
    if not result_path.exists():
        return payload_without_envelope(returncode), None
    try:
        return read_result(result_path), None
    except BaseException as exc:
        return None, f"exec result envelope could not be decoded: {exc}"


def _write_request_failure(
    path: Path,
    code: str,
    context: MeivaContext,
    timeout: float,
    state: Mapping[str, object] | None,
    launch: ExecLaunch,
    execution_identity: ExecutionIdentity | None,
) -> ExecCrashed | None:
    try:
        write_request(
            path,
            code=code,
            context=context.describe(),
            timeout_s=timeout,
            state=state,
            incarnation=context.original_incarnation,
            launch=launch,
            execution_identity=execution_identity,
        )
    except BaseException as exc:
        return ExecCrashed(output=f"exec subprocess request could not be written: {exc}", exc=exc)
    return None


# meiva:note
# An `exited` that ran no code, or whose Execution Host died under it, as the crash the agent
# sees; None when a process ran and was reaped.
def _not_run(exited: Exited) -> ExecCrashed | None:
    error = exited.start_error
    if error is not None:
        match error.kind:
            case StartErrorKind.EDITABLE_INSTALL_POISONED:
                return violation_refusal(error.violations)
            case StartErrorKind.EDITABLE_INSTALL_UNINSPECTABLE:
                return inspection_refusal(error.message)
            case StartErrorKind.SPAWN_FAILED | StartErrorKind.DUPLICATE_UNIT:
                return ExecCrashed(output=error.message, exc=OSError(error.message))
    if exited.killed_by is KilledBy.EXEC_LOST:
        message = (
            "the Execution Host was lost while this code ran (exec_lost): its process group was "
            "killed and whether it finished is unknown. Check for side effects before retrying."
        )
        return ExecCrashed(output=message, exc=ExecChildError("exec_lost", message, None))
    return None


# meiva:note
# Run `code` as one `exec_run` unit of the Execution Host behind `runner`. Returns the
# `ExecResult` sum type the exec node dispatches plus the raw child envelope (None when the child
# never wrote one): the envelope carries the state-update delta (plugin fields), which only this
# function can see. `killed_by` is authoritative for cancel and timeout; the child's outcome
# kinds are advisory except for lifecycle.
async def run_on_exec_host(
    code: str,
    context: MeivaContext,
    cancel_event: asyncio.Event,
    timeout: float,
    *,
    accumulation_max_chars: int,
    parent: ParentFacts,
    runner: ExecRunner,
    exec_dir: Path,
    ids: RunIds,
    settings: Mapping[str, object],
    state: Mapping[str, object] | None = None,
    execution_identity: ExecutionIdentity | None = None,
) -> tuple[ExecResult, ResultPayload | None]:
    agent_id = context.require_identity().agent_id
    clock = context.require_clock()
    prune_stale(exec_dir, agent_id, now=clock.now())
    request_path = make_request_path(exec_dir, agent_id, request_id=ids.request)
    result_path = make_result_path(exec_dir, agent_id, result_id=ids.result)
    launch = ExecLaunch(
        machine=parent.node,
        otlp_endpoint=resolve_otel_endpoint(parent.environ),
        settings=settings,
    )
    request_error = _write_request_failure(
        request_path, code, context, timeout, state, launch, execution_identity
    )
    if request_error is not None:
        return request_error, None

    stream = StreamingTextIO(max_chars=accumulation_max_chars)
    authority = parent.browser_authority
    caller = (
        authority.new_caller(agent_id) if authority is not None and agent_id is not None else None
    )
    environ = exec_trace_environment(parent.environ)
    if caller is not None:
        environ[BROWSER_CALLER_ENV] = caller
    child = plan_child_launch(parent, environ, agent_id, request_path, result_path)
    try:
        exited = await runner.run(
            Run(
                str(ids.unit),
                str(request_path),
                str(result_path),
                str(child.cwd),
                child.env,
                timeout,
            ),
            on_output=stream.write,
            cancel=cancel_event,
        )
        not_run = _not_run(exited)
        if not_run is not None:
            return not_run, None
        payload, envelope_error = read_result_envelope(result_path, exited.returncode)
        return (
            result_from_payload(
                stream.getvalue(),
                payload,
                cancelled=exited.killed_by is KilledBy.CANCEL,
                timed_out=exited.killed_by is KilledBy.TIMEOUT,
                envelope_error=envelope_error,
                stream_cap=stream.cap(),
                returncode=exited.returncode,
            ),
            payload,
        )
    finally:
        if authority is not None and caller is not None:
            authority.revoke(caller)
        for path in (request_path, result_path):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()


__all__ = ["RunIds", "run_on_exec_host"]
