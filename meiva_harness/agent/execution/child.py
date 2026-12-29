# meiva:note
# The child preserves the code-reached distinction and a full crash envelope, including a fallback when the normal protocol writer fails.
# meiva:link meiva_harness/agent/execution/docs/child-boundaries.md

from __future__ import annotations

import contextlib
import importlib
import io
import os
import random
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal, NoReturn, Protocol, TextIO
from uuid import UUID

from base.api_contracts.runtime.agent.identity import parse_agent_uuid
from base.api_contracts.runtime.execution.operation_ids import ExecutionIdentity, OperationIds
from base.clock import Clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import AGENT_ID_ENV
from base.host.env.agent_slices import LaunchedFields
from base.log import logger
from base.paths.home import user_home
from base.paths.host_home import host_home
from meiva.support.context import MeivaContext
from meiva.support.context.clients import ClientSet
from meiva.support.context.extensions import ExtensionRegistry
from meiva_harness.agent.execution.agent_traceback import (
    AGENT_CODE_FILENAME,
    exception_message,
    format_agent_traceback,
    format_full_traceback,
    register_agent_source,
)
from meiva_harness.agent.execution.protocol import RequestPayload, ResultPayload

WATCHDOG_MARGIN_S = 5.0


WATCHDOG_EXIT_CODE = 124

HOST_POLL_S = 0.5

_RESULT_KIND: dict[type[BaseException], Literal["cancelled", "timed_out"]] = {
    KeyboardInterrupt: "cancelled",
    TimeoutError: "timed_out",
}


class _Sdk(Protocol):
    state: object

    # meiva:note
    # The module declares `state_update: dict[str, object]` but the slot holds whatever a plugin set
    # (`process_context.set_state_update(value: object)`), so this pair reads the value as `object`
    # and the child narrows it before it reaches an envelope.
    @property
    def state_update(self) -> object: ...

    @state_update.setter
    def state_update(self, value: object) -> None: ...


@dataclass(frozen=True)
class ChildContext:
    meiva: _Sdk
    boot_started_at: float


def import_runtime(boot_started_at: float) -> ChildContext:
    import meiva

    return ChildContext(meiva=meiva, boot_started_at=boot_started_at)


def line_buffered_output() -> None:
    # meiva:note
    # `sys.stdout`/`sys.stderr` are typed `TextIO | Any`; a launched child's streams are
    # `TextIOWrapper`, the one stream type that carries `reconfigure`.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(line_buffering=True)


def _raise_keyboard_interrupt(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def _raise_timeout_error(_signum: int, _frame: object) -> None:
    raise TimeoutError("exec subprocess timed out")


# meiva:note
# These handlers say what a signal from the host means to this process. A process the agent forks
# is an ordinary one: SIGTERM ends it (`multiprocessing.Process.terminate` relies on that) instead
# of raising a deadline that never passed. A handler the agent installed itself stays.
def _restore_default_signals() -> None:
    if signal.getsignal(signal.SIGINT) is _raise_keyboard_interrupt:
        _ = signal.signal(signal.SIGINT, signal.default_int_handler)
    if signal.getsignal(signal.SIGTERM) is _raise_timeout_error:
        _ = signal.signal(signal.SIGTERM, signal.SIG_DFL)


def _install_signal_handlers() -> None:
    signal.signal(signal.SIGINT, _raise_keyboard_interrupt)
    signal.signal(signal.SIGTERM, _raise_timeout_error)
    os.register_at_fork(after_in_child=_restore_default_signals)


# meiva:note
# Only the main thread runs Python signal handlers. A signal delivered to a helper
# can leave the main thread blocked in a syscall. Block before start so the new
# thread inherits the mask even before it enters run().
def _start_helper_thread(thread: threading.Thread) -> None:
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    try:
        thread.start()
    finally:
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def _arm_watchdog(timeout_s: float) -> None:
    from meiva_harness.agent.execution.domain import KILL_GRACE_S

    margin = float(os.environ.get("MEIVA_EXEC_WATCHDOG_MARGIN_S", WATCHDOG_MARGIN_S))
    delay = timeout_s + KILL_GRACE_S + margin

    def _timeout() -> None:
        os._exit(WATCHDOG_EXIT_CODE)

    timer = threading.Timer(delay, _timeout)
    timer.daemon = True
    _start_helper_thread(timer)


# meiva:note
# The agent the spawn named in the environment, or None for an identity-less child.
def _agent_id_of(environ: Mapping[str, str]) -> UUID | None:
    raw = environ.get(AGENT_ID_ENV)
    return None if raw is None else parse_agent_uuid(raw)


def init_logger(agent_id: UUID | None, *, now: Callable[[], datetime], home: Path) -> None:
    if agent_id is None:
        return
    from base import telemetry
    from base.log.process import init_subprocess_logger

    init_subprocess_logger(agent_id=agent_id, home=home)
    telemetry.bind_process_agent(agent_id)
    telemetry.bind_process_clock(now)


def emit_child_boot_timing(child: ChildContext, *, now: float) -> None:
    duration_ms = (now - child.boot_started_at) * 1000
    logger.info(
        "exec child boot completed in {duration_ms:.1f}ms",
        event="exec_child_boot",
        duration_ms=duration_ms,
    )


# meiva:note
# The built-in features sit above this package in the layering (they import the agent runtime), so
# the child reaches them by their module names, as `meiva/__init__.py` reaches the agent-side
# loader. `code.surface` (project context and skill roots, light imports, installed at boot) and
# `registry` (graph contributions, loaded when the state slot first materializes) are the whole
# composition.
_FEATURES = "meiva_harness.features"


def builtin_registry() -> ExtensionRegistry:
    module = importlib.import_module(f"{_FEATURES}.registry")
    factory = object_of(getattr, module, "builtin_registry")
    if not callable(factory):
        raise TypeError("builtin_registry must be callable")
    registry: object = factory()
    if isinstance(registry, ExtensionRegistry):
        return registry
    raise TypeError("builtin_registry() must return an ExtensionRegistry")


class _LazyStateSlot:
    # meiva:note
    # The proxy's own fields are declared so a method reads them as their real types: `__getattr__`
    # forwards every other name to the state object and `__setattr__` writes through to it, so the
    # constructor keeps `object.__setattr__` and only attribute reads use the declared types.
    _payload: RequestPayload
    _meiva: _Sdk
    _real: object | None

    def __init__(self, payload: RequestPayload, meiva: _Sdk) -> None:
        object.__setattr__(self, "_payload", payload)
        object.__setattr__(self, "_meiva", meiva)
        object.__setattr__(self, "_real", None)

    def materialize(self) -> None:
        if self._real is not None:
            return
        meiva = self._meiva
        from meiva_harness.agent.state import build_agent_state

        state_cls = build_agent_state(builtin_registry())
        snapshot = self._payload.materialize_state()
        real = state_cls.model_validate(snapshot)
        object.__setattr__(self, "_real", real)
        meiva.state = real

    # meiva:note
    # The name arrives from agent code at run time; the value leaves as `object` and the caller
    # narrows it, which is what `base.host.boundary.untyped` means by reading a dynamic attribute.
    def __getattr__(self, name: str) -> object:
        self.materialize()
        return object_of(getattr, self._real, name)

    def __setattr__(self, name: str, value: object) -> None:
        self.materialize()
        setattr(self._real, name, value)


def build_state_slot(child: ChildContext, payload: RequestPayload) -> None:
    if payload.state_raw is None:
        return
    child.meiva.state = _LazyStateSlot(payload, child.meiva)
    child.meiva.state_update = {}


def _take_result_state_update(
    child: ChildContext, payload: ResultPayload, *, state_injected: bool
) -> None:
    if not state_injected:
        return
    update = child.meiva.state_update
    if not is_object_dict(update):
        payload.state_update_error = (
            f"plugin tampered with meiva.state_update: expected dict, got {type(update).__name__}"
        )
        return

    payload.state_update = update or None


# meiva:note
# The machine's shared applications must outlive a runaway exec. systemd hands user units
# oom_score_adj=300 (browser, editor, input method), so a worker left at the inherited 0 is
# *safer* for the kernel than the apps it starves: an 8.29 GiB export killed
# chrome and typeless on ubuntu while its own score stayed 0. Raising only our own
# score puts the kernel's first choice on the process we can simply run again.
OOM_SCORE_ADJ_ENV = "MEIVA_EXEC_OOM_SCORE_ADJ"
DEFAULT_OOM_SCORE_ADJ = 800
OOM_SCORE_ADJ_PATH = Path("/proc/self/oom_score_adj")


# meiva:note
# Raise only this process's score: a value the kernel reads before it decides whom to kill.
# Returns what was written, or None when the preference is off or the file does not exist.
def apply_oom_preference(env: Mapping[str, str], path: Path) -> int | None:
    raw = env.get(OOM_SCORE_ADJ_ENV)
    try:
        score = DEFAULT_OOM_SCORE_ADJ if raw in (None, "") else int(raw)
    except ValueError:
        score = DEFAULT_OOM_SCORE_ADJ
    score = min(max(score, 0), 1000)
    if score == 0:
        return None
    with contextlib.suppress(OSError):
        path.write_text(str(score), encoding="utf-8")
        return score
    return None


# meiva:note
# The stream is whatever object agent code left in `sys`; its failure must not replace the outcome
# of the run that is being reported.
def _flush(stream: TextIO) -> None:
    try:
        stream.flush()
    except Exception:
        logger.opt(exception=True).warning("exec child: an output stream could not be flushed")


# meiva:note
# Agent code may have replaced, closed or redirected its stdout. What it still buffers goes first,
# to keep the order of the output; the traceback then goes to the stream the child started with. A
# stream that no longer accepts it costs nothing: the result envelope carries the same text.
def _print_traceback(text: str, stdout: TextIO) -> None:
    _flush(sys.stdout)
    with contextlib.suppress(OSError, ValueError):
        _ = stdout.write(text)
        stdout.flush()


# meiva:note
# `os.fork()` in agent code returns twice, and both processes run on to the end of that code. The
# result envelope and the SDK connections belong to the process the host launched, so a copy ends
# here with the status a Python program would have, and leaves both alone, also when a signal
# interrupts these last steps.
def _end_forked_copy(failure: BaseException | None, stdout: TextIO) -> NoReturn:
    status = 0
    try:
        if isinstance(failure, SystemExit) and isinstance(failure.code, int | None):
            status = failure.code or 0
        elif failure is not None:
            status = 1
            _print_traceback(format_agent_traceback(failure), stdout)
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and not thread.daemon:
                thread.join()
        _flush(sys.stdout)
        _flush(sys.stderr)
    finally:
        os._exit(status & 0xFF)


def _execute(code: str, agent_globals: dict[str, object], stdout: TextIO) -> None:
    launched = os.getpid()
    try:
        # meiva:note
        # Without `dont_inherit`, agent code would compile under this module's own `annotations`
        # future import: annotations become strings, and `@dataclass` fails on them.
        exec(compile(code, AGENT_CODE_FILENAME, "exec", dont_inherit=True), agent_globals)
    except BaseException as exc:
        if os.getpid() != launched:
            _end_forked_copy(exc, stdout)
        raise
    if os.getpid() != launched:
        _end_forked_copy(None, stdout)


def run_code(
    code: str, payload: ResultPayload, *, execution_identity: ExecutionIdentity | None = None
) -> None:
    import meiva
    from meiva.sdk_surface.context.process import process_context
    from meiva.sdk_surface.introspection.help import HelpRouter
    from meiva.support.sdk.tally import SdkCallTally, tally_entries

    register_agent_source(code)
    import builtins

    # meiva:note
    # `__builtins__` is untyped and differs in shape (a dict in an imported module, the module in
    # `__main__`); `vars(builtins)` is the same mapping this module's `__builtins__` holds.
    builtins_map: dict[str, object] = dict(vars(builtins))
    original_help = builtins_map["help"]
    if not callable(original_help):
        raise TypeError("builtins.help is not callable")
    builtins_map["help"] = HelpRouter(original_help, meiva_help=meiva.help)
    fresh_globals: dict[str, object] = {
        "__name__": "__agent_code__",
        "__builtins__": builtins_map,
    }
    tally = SdkCallTally()
    execution_context = process_context.current_context()
    operation_ids = None if execution_identity is None else OperationIds(execution_identity)
    process_context.bind_context(
        replace(execution_context, sdk_calls=tally, operation_ids=operation_ids)
    )
    stdout = sys.stdout
    try:
        payload.code_reached = True
        _execute(code, fresh_globals, stdout)
    except BaseException as exc:
        from base.api_contracts.runtime.execution.lifecycle_signals import LifecycleExit, SystemHalt

        if isinstance(exc, LifecycleExit):
            payload.kind = "lifecycle"
            payload.lifecycle_type = type(exc).__name__
            if isinstance(exc, SystemHalt):
                payload.compact_summary = exc.summary
            return

        payload.kind = _RESULT_KIND.get(type(exc), "crashed")
        payload.exc_type = type(exc).__name__
        payload.exc_msg = exception_message(exc)
        payload.full_traceback = format_full_traceback(exc)
        payload.agent_traceback = format_agent_traceback(exc)
        _print_traceback(payload.agent_traceback, stdout)
    finally:
        payload.sdk_calls = tally_entries(tally.snapshot())
        process_context.bind_context(execution_context)


# meiva:note
# The context the child binds for its request: the host's description of it, joined with the roots
# this process reads once at start (clock, homes, generator and bus), none of which crosses the
# request envelope.
def _request_context(
    request: RequestPayload,
    *,
    home: Path,
    clock: Clock,
    context: MeivaContext,
    model: object,
) -> MeivaContext:
    rng = context.require_rng()
    account_home = user_home()
    return replace(
        MeivaContext.from_description(
            request.context,
            clients=context.clients,
            host_identity=context.require_host_identity(),
            environ=os.environ,
        ),
        clock_factory=lambda: clock,
        meiva_home=home,
        exec_model=model if isinstance(model, str) else None,
        user_home=account_home,
        host_home=host_home(os.environ, user_home=account_home),
        environ=os.environ,
        rng=rng,
    )


def builtin_exec_surface() -> object:
    module = importlib.import_module(f"{_FEATURES}.code.surface")
    factory = object_of(getattr, module, "surface")
    if not callable(factory):
        raise TypeError("code.surface.surface must be callable")
    return factory()


def run_child(
    request: RequestPayload,
    report_request_read: Callable[[], None],
    result_path: str,
    boot_started_at: float,
    *,
    clock: Clock,
    context: MeivaContext,
) -> None:
    child = import_runtime(boot_started_at)
    from base.paths.home import resolve_meiva_home
    from meiva_harness.agent.execution.protocol import write_result

    home = resolve_meiva_home()
    init_logger(_agent_id_of(os.environ), now=clock.now, home=home)
    report_request_read()
    payload = ResultPayload(kind="done")

    settings = LaunchedFields(request.launch.settings)
    from meiva.sdk_surface.context.process import process_context

    process_context.bind_context(
        _request_context(
            request,
            home=home,
            clock=clock,
            context=context,
            model=settings.service_field_value("llm_model"),
        )
    )

    import meiva
    from meiva.boot import initialize_context
    from meiva.sdk_surface.context.installation.state import require_surface

    init_logger(request.agent_id, now=clock.now, home=home)
    initialize_context(
        meiva.context,
        launched=settings,
        clients=meiva.context.clients,
        sdk=require_surface(builtin_exec_surface()),
    )
    from meiva_harness.agent.process_boot import apply_per_agent_sdk_disable

    def read_agent_default(_domain: str, field: str) -> object:
        return settings.service_field_value(field)

    apply_per_agent_sdk_disable(default_reader=read_agent_default)
    build_state_slot(child, request)

    if request.timeout_s > 0:
        _arm_watchdog(request.timeout_s)

    try:
        emit_child_boot_timing(child, now=time.perf_counter())
    except BaseException as exc:
        write_crashed_result(result_path, exc, code_reached=False)
        return
    try:
        run_code(request.code, payload, execution_identity=request.execution_identity)
    except BaseException as exc:
        write_crashed_result(result_path, exc, code_reached=payload.code_reached)
        return
    finally:
        _take_result_state_update(child, payload, state_injected=request.state_raw is not None)

    try:
        write_result(Path(result_path), payload)
    except BaseException as write_exc:
        write_crashed_result(result_path, write_exc, code_reached=payload.code_reached)


# meiva:note
# Release the SDK context only when this process got far enough to import it: a boot failure before
# that point must not turn its crash path into an import of the module that failed to load.
def _unbind_exec_context() -> MeivaContext | None:
    if "meiva.sdk_surface.context.process.process_context" not in sys.modules:
        return None
    from meiva.sdk_surface.context.process.process_context import unbind_context

    return unbind_context()


def main() -> None:
    boot_started_at = time.perf_counter()
    request_path = os.environ.get("MEIVA_EXEC_REQUEST_FILE")
    result_path = os.environ.get("MEIVA_EXEC_RESULT_FILE")
    if not request_path or not result_path:
        sys.stderr.write(
            "meiva_harness.agent.execution.child needs MEIVA_EXEC_REQUEST_FILE and MEIVA_EXEC_RESULT_FILE "
            "in the environment — spawn it via meiva_harness.agent.graph.exec._subprocess\n"
        )
        raise SystemExit(2)
    _run_child_process(request_path, result_path, boot_started_at)


def _run_child_process(request_path: str, result_path: str, boot_started_at: float) -> None:
    clients: ClientSet | None = None
    apply_oom_preference(os.environ, OOM_SCORE_ADJ_PATH)
    try:
        line_buffered_output()
        _install_signal_handlers()
        from base.api_contracts.runtime.machine_identity import MachineFacts
        from meiva.boot import ClientInputs, launched_clock, process_clients
        from meiva_harness.agent.execution.protocol import read_request_deferring_report

        request, report_request_read = read_request_deferring_report(Path(request_path))
        launch = request.launch
        host_identity = MachineFacts.of(name=launch.machine)
        clock = launched_clock(os.environ)
        clients = process_clients(inputs=ClientInputs.launched())
        # meiva:note
        # The generator this process reads once at start: the keyed SDK requests a child makes
        # (pin-or-mint idempotency keys) mint from the context's `rng`.
        context = MeivaContext(
            clients=clients,
            host_identity=host_identity,
            environ=os.environ,
            rng=random.SystemRandom(),
        )
        run_child(
            request,
            report_request_read,
            result_path,
            boot_started_at,
            clock=clock,
            context=context,
        )
    except BaseException as exc:
        write_crashed_result(result_path, exc)
    finally:
        context = _unbind_exec_context()
        if context is not None and context.clients is not clients:
            context.clients.close()
        if clients is not None:
            clients.close()


def write_crashed_result(
    result_path: str, exc: BaseException, *, code_reached: bool | None = False
) -> None:
    payload = ResultPayload(
        kind="crashed",
        exc_type=type(exc).__name__,
        exc_msg=exception_message(exc),
        full_traceback=format_full_traceback(exc),
        code_reached=code_reached,
    )
    try:
        from meiva_harness.agent.execution.protocol import write_result as runtime_write_result

        runtime_write_result(Path(result_path), payload)
        return
    except BaseException:
        try:
            from meiva_harness.agent.execution.protocol import write_result_stdlib

            write_result_stdlib(Path(result_path), payload)
        finally:
            logger.opt(exception=True).warning(
                "exec child: the result envelope writer failed; fell back to the stdlib writer"
            )


# meiva:note
# Blocks on the host's end of the control pipe for the life of the process. The host spawns
# this process with a pipe on stdin and keeps the write end until it has reaped it, so
# end-of-file means the host is gone (or is closing a reaped child) and this process group
# dies; a process that is not a group leader kills only itself, never the host's group. The
# thread never stops or joins: its only exit is the kill, and the interpreter does not wait
# for a daemon thread.
#
# Agent code can close the descriptor too (`os.closerange`, a daemonizing library), and macOS then
# reports end-of-file to the blocked read. A descriptor that is gone or names another file says
# nothing about the host, so from there on the watch asks who this process's parent is.
class _HostDeathWatch(threading.Thread):
    def __init__(self, control: int) -> None:
        super().__init__(name="parent-stdin-death-watch", daemon=True)
        self._control = control
        self._pipe = os.fstat(control)
        self._host = os.getppid()

    def _holds_control_pipe(self) -> bool:
        try:
            return os.path.samestat(os.fstat(self._control), self._pipe)
        except OSError:
            return False

    def run(self) -> None:
        with contextlib.suppress(OSError):
            while os.read(self._control, 4096):
                pass
        if not self._holds_control_pipe():
            while os.getppid() == self._host:
                time.sleep(HOST_POLL_S)
        if os.getpgrp() == os.getpid():
            os.killpg(os.getpgrp(), signal.SIGKILL)
        os.kill(os.getpid(), signal.SIGKILL)


# meiva:note
# Arm the host-death watch before anything else. User code keeps /dev/null as stdin; the
# control pipe moves to a duplicate that only the watch reads. The group is this process's
# own session group, so its descendants die with it unless they left the group.
def die_with_host() -> None:
    control = os.dup(0)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    _start_helper_thread(_HostDeathWatch(control))


def run_as_entry() -> None:
    die_with_host()
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()


if __name__ == "__main__":
    run_as_entry()
