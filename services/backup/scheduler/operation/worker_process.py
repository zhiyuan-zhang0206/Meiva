"""Run a trusted backup worker with bounded stop and private artifact staging."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import types
from collections.abc import Callable, Mapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard

from base.clock import Timers
from base.host.boundary.untyped import object_of
from base.native_process.os_platform import LockTimeoutError, file_lock
from services.backup.pipeline import low_priority_command
from services.backup.scheduler.operation.restore_scope import scope_command
from services.backup.scheduler.operation.staging import (
    OperationBusyError,
    OperationDeferred,
    OperationKind,
    cleanup,
    publish_result,
)

_log = logging.getLogger(__name__)
_CODE_ROOT = Path(__file__).resolve().parents[4]
BOOTSTRAP = Path(__file__).with_name("worker_bootstrap.py")


def _interrupt(signum: int, _frame: types.FrameType | None) -> None:
    # A repeated stop must not interrupt the worker's own cleanup halfway through.
    signal.signal(signum, signal.SIG_IGN)
    raise KeyboardInterrupt


def _is_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def worker_request(argv: list[str]) -> tuple[dict[str, object], Path]:
    """Enter one fixed worker; SIGTERM unwinds its normal cleanup.

    The request is complete before launch. The worker never signals its own
    group: its controller owns bounded stop signaling.
    """
    signal.signal(signal.SIGTERM, _interrupt)
    if len(argv) < 3:
        raise SystemExit("usage: python -m <operation worker> REQUEST RESULT")
    request_path, result_path = Path(argv[-2]), Path(argv[-1])
    if not request_path.is_file():
        # meiva:note
        # A launch with no request never reaches the worker body: the controller
        # writes it before the child starts.
        raise SystemExit("usage: python -m <operation worker> REQUEST RESULT")
    value = object_of(json.loads, request_path.read_text())
    if not _is_object_dict(value):
        raise TypeError("operation request must be an object")
    return dict(value), result_path


def _result_object(path: Path) -> dict[str, object]:
    try:
        value = object_of(json.loads, path.read_text())
    except (OSError, ValueError) as exc:
        raise RuntimeError("operation result is missing or invalid") from exc
    if not _is_object_dict(value):
        raise TypeError("operation result must be an object")
    return dict(value)


def _deferral(result: dict[str, object]) -> OperationDeferred | None:
    if set(result) != {"deferred", "detail"}:
        return None
    reason, detail = result["deferred"], result["detail"]
    if not isinstance(reason, str) or not isinstance(detail, str):
        raise TypeError("operation deferral must name its reason and detail")
    return OperationDeferred(reason, detail)


def _operation_tail(path: Path) -> str:
    with path.open("rb") as output:
        output.seek(max(0, path.stat().st_size - 4000))
        return output.read().decode(errors="replace")


async def _to_completion[T](
    step: Callable[[], T],
) -> tuple[asyncio.Future[T], BaseException | None]:
    """Finish one launch, cleanup or commit step off the event loop, even when this task is stopped.

    A cancellation or KeyboardInterrupt that arrives meanwhile is returned, not
    raised: the caller receives the step's real outcome and then
    propagates the stop. The loop and its health server stay responsive.
    """
    future = asyncio.get_running_loop().run_in_executor(None, step)
    stopped: BaseException | None = None
    while not future.done():
        try:
            await asyncio.wait({future})
        except GeneratorExit:
            raise
        except BaseException as exc:  # A stop waits for the step it interrupted.
            stopped = stopped or exc
    return future, stopped


def _complete[T](future: asyncio.Future[T], stopped: BaseException | None) -> T:
    """The step's value; a deferred stop still wins over it and its failure."""
    if stopped is None:
        return future.result()
    failure = future.exception()
    if failure is not None:
        stopped.add_note(f"interrupted worker step failed: {failure!r}")
    raise stopped


async def run_operation(
    module: str,
    request: Mapping[str, object],
    *,
    kind: OperationKind,
    env: dict[str, str],
    timers: Timers,
    timeout_s: float = 6 * 3600,
) -> CompletedOperation:
    """Run a trusted worker; accept only zero exit and a valid result object.

    Each operation uses independent private scratch. Cancellation asks the
    worker to unwind, then bounds termination of its known child/group. There
    is no durable custody, orphan census, quarantine or blocked-kind retirement.
    """
    kind.control_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    held = ExitStack()
    try:
        held.enter_context(file_lock(kind.control_root / ".lock", timeout_s=0))
    except LockTimeoutError as exc:
        held.close()
        raise OperationBusyError(f"{kind.name} operation is already running") from exc
    try:
        work = Path(tempfile.mkdtemp(prefix=".operation-", dir=kind.control_root))
    except BaseException:
        held.close()
        raise
    process: subprocess.Popen[bytes] | None = None
    try:
        future, cancelled = await _to_completion(lambda: _launch(module, work, env, request, kind))
        process = future.result()
        _raise_stopped(cancelled)
        await _await_operation(process, deadline=timers.monotonic() + timeout_s, timers=timers)
        result = _finished_result(process, work)
        return CompletedOperation(kind, work, result, held)
    except BaseException as original:
        try:
            if process is not None:
                (await _to_completion(lambda: _stop_worker(process, kind.grace_s)))[0].result()
            (await _to_completion(lambda: cleanup(kind, work)))[0].result()
        except BaseException as failure:
            original.add_note(f"operation cleanup failed at {work}: {failure!r}")
            _log.error("backup staging cleanup failed at %s: %r", work, failure)
        held.close()
        raise


def _raise_stopped(stopped: BaseException | None) -> None:
    if stopped is not None:
        raise stopped


def _finished_result(process: subprocess.Popen[bytes], work: Path) -> dict[str, object]:
    if process.returncode != 0:
        raise RuntimeError(
            f"operation exited {process.returncode}: {_operation_tail(work / 'stderr.log')}"
        )
    result = _result_object(work / "result.json")
    deferred = _deferral(result)
    if deferred is not None:
        raise deferred
    return result


def _launch(
    module: str, work: Path, env: dict[str, str], request: Mapping[str, object], kind: OperationKind
) -> subprocess.Popen[bytes]:
    bootstrap = [sys.executable, "-I", "-B", str(BOOTSTRAP)]
    prefix: list[str] = []
    limits: list[str] = []
    if kind.restore_io is not None:
        scope = scope_command(kind.restore_io, bootstrap, env=env)
        if isinstance(scope, str):
            request = {
                **request,
                "targeted_reason": scope,
                "read_limit_bps": kind.restore_io.bytes_per_second,
            }
        else:
            prefix, limits = scope.prefix, scope.limits
    publish_result(work / "request.json", request)
    argv = [
        *bootstrap,
        str(_CODE_ROOT),
        module,
        *limits,
        str(work / "request.json"),
        str(work / "result.json"),
    ]
    with (work / "stdout.log").open("xb") as stdout, (work / "stderr.log").open("xb") as stderr:
        os.fchmod(stdout.fileno(), 0o600)
        os.fchmod(stderr.fileno(), 0o600)
        return subprocess.Popen(  # noqa: S603 -- fixed trusted worker in this checkout
            [*prefix, *low_priority_command(argv)],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            env=env,
            cwd=_CODE_ROOT,
            close_fds=True,
        )


async def _await_operation(
    process: subprocess.Popen[bytes], *, deadline: float, timers: Timers
) -> None:
    while process.poll() is None:
        if timers.monotonic() >= deadline:
            raise TimeoutError("operation exceeded its execution bound")
        await timers.asleep(0.05)


def _stop_worker(process: subprocess.Popen[bytes], grace_s: float) -> None:
    """Bound stop of the known live worker/group; no family-disappearance proof."""
    if process.poll() is not None:
        return
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=3)


@dataclass(frozen=True)
class CompletedOperation:
    """A zero-exit worker result awaiting artifact validation and publication."""

    kind: OperationKind
    work: Path
    result: dict[str, object]
    held: ExitStack = field(default_factory=ExitStack, compare=False, repr=False)

    async def commit[T](self, accept: Callable[[], T]) -> T:
        """Validate/publish off the event loop, then remove private staging."""
        with self.held:
            try:
                return _complete(*await _to_completion(accept))
            finally:
                _complete(*await _to_completion(lambda: cleanup(self.kind, self.work)))
