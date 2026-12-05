# meiva:note
# The child preserves the code-reached distinction and a full crash envelope, including a fallback when the normal protocol writer fails.
# meiva:link agent/execution/docs/child-boundaries.md

from __future__ import annotations

import contextlib
import io
import json
import os
import random
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

from agent.execution.delivery_plan import (
    delivers_telemetry,
    plan_finalize,
    rewrites_result_after_delivery_failure,
)
from agent.execution.protocol import RequestPayload, ResultPayload
from base.agents.context import MeivaContext, deferred_event_bus
from base.agents.context.clients import ClientSet
from base.agents.sdk.operation_ids import ExecutionIdentity, OperationIds
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import AGENT_ID_ENV
from base.log import logger

WATCHDOG_MARGIN_S = 5.0


WATCHDOG_EXIT_CODE = 124

_RESULT_KIND: dict[type[BaseException], Literal["cancelled", "timed_out"]] = {
    KeyboardInterrupt: "cancelled",
    TimeoutError: "timed_out",
}


# meiva:note
# The one thing the framework overlay needs from the boot configuration. Importing `base.config`
# boots the lite configuration, and the entry reports a boot failure as a crash envelope, so the
# module cannot name `ConfigBoot` at import time: `main` imports it inside its guard and the child
# names the capability here.
class _FieldSetter(Protocol):
    def set_field(self, name: str, value: object) -> None: ...


class _Sdk(Protocol):
    state: object

    # meiva:note
    # The module declares `state_update: dict[str, Any]` but the slot holds whatever a plugin set
    # (`process_context.set_state_update(value: object)`), so this pair reads the value as `object`
    # and the child narrows it before it reaches an envelope.
    @property
    def state_update(self) -> object: ...

    @state_update.setter
    def state_update(self, value: object) -> None: ...

    # meiva:note
    # `validate_state` is `base.packages.plugins.loading.StateGate`; naming that alias would import
    # the plugin stack this module keeps off its import path, so the view accepts any callable and
    # the SDK's own signature checks the argument.
    def ensure_plugins_loaded(
        self, *, surface: bool, validate_state: Callable[..., object] | None
    ) -> None: ...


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


def _install_signal_handlers() -> None:

    def _raise_keyboard_interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    def _raise_timeout_error(_signum: int, _frame: object) -> None:
        raise TimeoutError("exec subprocess timed out")

    signal.signal(signal.SIGINT, _raise_keyboard_interrupt)
    signal.signal(signal.SIGTERM, _raise_timeout_error)


def _arm_watchdog(timeout_s: float) -> None:
    from base.native_process.exec_domain import KILL_GRACE_S

    margin = float(os.environ.get("MEIVA_EXEC_WATCHDOG_MARGIN_S", WATCHDOG_MARGIN_S))
    delay = timeout_s + KILL_GRACE_S + margin

    def _timeout() -> None:
        os._exit(WATCHDOG_EXIT_CODE)

    timer = threading.Timer(delay, _timeout)

    timer.daemon = True
    timer.start()


def pop_overlay_env() -> tuple[dict[str, object] | None, dict[str, object] | None]:
    import json as _json

    from base.host.env.agent_env import AGENT_BIRTH_CONFIG_ENV, AGENT_CONFIG_OVERLAY_ENV

    maps: dict[str, dict[str, object] | None] = {}
    for env_name in (AGENT_BIRTH_CONFIG_ENV, AGENT_CONFIG_OVERLAY_ENV):
        raw = os.environ.pop(env_name, "")
        if not raw:
            maps[env_name] = None
            continue
        value = object_of(_json.loads, raw)
        if not is_object_dict(value):
            raise TypeError(f"{env_name} must be a JSON object, got {type(value).__name__}")
        maps[env_name] = value
    return (
        maps[AGENT_BIRTH_CONFIG_ENV],
        maps[AGENT_CONFIG_OVERLAY_ENV],
    )


def apply_framework_overlay(
    birth: dict[str, object] | None,
    overlay: dict[str, object] | None,
    *,
    config: _FieldSetter,
    home: Path,
) -> bool:
    applied = False
    for value in (birth, overlay):
        if value:
            from pydantic import ValidationError

            from base.packages.plugins.config_registration import plan_config_overlay
            from base.packages.plugins.plugin_errors import InvalidConfigOverlay

            for field, field_value in plan_config_overlay(value, home=home).framework_fields:
                try:
                    config.set_field(field, field_value)
                except ValidationError as error:
                    raise InvalidConfigOverlay(
                        f"overlay field type validation failed (framework): {error}"
                    ) from error
            applied = True
    return applied


def apply_plugin_overlay(
    birth: dict[str, object] | None, overlay: dict[str, object] | None
) -> None:
    for value in (birth, overlay):
        if value:
            from meiva.sdk_surface import install

            install.apply_config_overlay(value)


# meiva:note
# The agent the spawn named in the environment, or None for an identity-less child.
def _agent_id_of(environ: Mapping[str, str]) -> int | None:
    raw = environ.get(AGENT_ID_ENV)
    return None if raw is None else int(raw)


def init_logger(
    agent_id: int | None,
    *,
    clients: ClientSet,
    machine_reader: Callable[[], str],
    environ: Mapping[str, str],
    home: Path,
    deployed_sha: str | None = None,
) -> None:
    if agent_id is None:
        return
    from base.log.process import init_subprocess_logger

    init_subprocess_logger(agent_id=agent_id, home=home)
    try:
        from base.telemetry.process_logging import add_event_sink

        add_event_sink(
            process="agent-exec",
            agent_id=agent_id,
            producer=clients.event_pipeline,
            machine_reader=machine_reader,
            home=home,
            deployed_sha=deployed_sha,
        )
    except Exception:
        logger.warning(
            "[exec-child] event pipeline sink unavailable — sdk_call events "
            "for this exec reach the file sink only",
            agent_id=agent_id,
        )
        return
    from base.telemetry.delivery.defer_plan import child_defer_plan

    clients.event_pipeline().defer_exports(child_defer_plan(environ))


def emit_child_boot_timing(child: ChildContext, *, clients: ClientSet, now: float) -> None:
    duration_ms = (now - child.boot_started_at) * 1000
    extra: dict[str, object] = {}
    deferred = clients.exports_deferred()
    if deferred is not None:
        extra["otlp_deferred"] = deferred
    logger.info(
        "exec child boot completed in {duration_ms:.1f}ms",
        event="exec_child_boot",
        duration_ms=duration_ms,
        **extra,
    )


class _LazyStateSlot:
    # meiva:note
    # The proxy's own fields are declared so a method reads them as their real types: `__getattr__`
    # forwards every other name to the state object and `__setattr__` writes through to it, so the
    # constructor keeps `object.__setattr__` and only attribute reads use the declared types.
    _payload: RequestPayload
    _meiva: _Sdk
    _home: Path
    _real: object | None

    def __init__(self, payload: RequestPayload, meiva: _Sdk, home: Path) -> None:
        object.__setattr__(self, "_payload", payload)
        object.__setattr__(self, "_meiva", meiva)
        object.__setattr__(self, "_home", home)
        object.__setattr__(self, "_real", None)

    def materialize(self) -> None:
        if self._real is not None:
            return

        meiva = self._meiva
        home = self._home
        from agent.state import build_agent_state, plugin_state_schema

        meiva.ensure_plugins_loaded(surface=False, validate_state=plugin_state_schema)
        from base.packages.plugins.loading.registry import build_registry

        state_cls = build_agent_state(build_registry(validate_state=plugin_state_schema, home=home))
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


def build_state_slot(child: ChildContext, payload: RequestPayload, *, home: Path) -> None:
    if payload.state_raw is None:
        return
    child.meiva.state = _LazyStateSlot(payload, child.meiva, home)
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
# *safer* for the kernel than the apps it starves: on 2026-10-22 an 8.29 GiB export killed
# chrome and typeless on ubuntu while its own score stayed 0 (#5543). Raising only our own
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


def run_code(
    code: str, payload: ResultPayload, *, execution_identity: ExecutionIdentity | None = None
) -> None:
    import meiva
    from agent.execution.agent_traceback import (
        format_agent_traceback,
        format_full_traceback,
        register_agent_source,
    )
    from base.agents.sdk import telemetry as sdk_usage_telemetry
    from meiva.sdk_surface import process_context
    from meiva.sdk_surface.help import HelpRouter
    from meiva.sdk_surface.installation import installed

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
    tally = sdk_usage_telemetry.SdkCallTally()
    execution_context = process_context.current_context()
    installation = installed()
    sampling = (
        contextlib.nullcontext() if installation is None else installation.sampling.execution()
    )
    operation_ids = None if execution_identity is None else OperationIds(execution_identity)
    process_context.bind_context(
        replace(execution_context, sdk_calls=tally, operation_ids=operation_ids)
    )
    try:
        payload.code_reached = True

        with sampling:
            exec(compile(code, "<agent_code>", "exec"), fresh_globals)
    except BaseException as exc:
        from base.agents.lifecycle import LifecycleExit

        if isinstance(exc, LifecycleExit):
            payload.kind = "lifecycle"
            payload.lifecycle_type = type(exc).__name__
            return

        payload.kind = _RESULT_KIND.get(type(exc), "crashed")
        payload.exc_type = type(exc).__name__
        payload.exc_msg = str(exc)[:2000]
        payload.full_traceback = format_full_traceback(exc)
        sys.stdout.write(format_agent_traceback(exc))
        sys.stdout.flush()
    finally:
        payload.sdk_calls = sdk_usage_telemetry.tally_entries(tally.snapshot())
        process_context.bind_context(execution_context)


def finalize_telemetry(*, clients: ClientSet | None) -> None:
    if "base.telemetry" not in sys.modules:
        return
    from base import telemetry

    owned: telemetry.DrainResult | None = None if clients is None else clients.sync_events()
    plan = plan_finalize(
        owned_unfinished=None
        if owned is None
        else owned.status is telemetry.DrainStatus.UNFINISHED,
        ordinary_unfinished=telemetry.sync().status is telemetry.DrainStatus.UNFINISHED,
    )
    if plan.warn_owned_unfinished:
        logger.warning(
            "exec child: owned telemetry delivery is unfinished; "
            "queued records may be lost or land later"
        )
    if plan.warn_ordinary_unfinished:
        logger.warning(
            "exec child: ordinary telemetry delivery is unfinished; "
            "queued records may be lost or land later"
        )
    if plan.finalize_owned and clients is not None:
        clients.finalize_events()


def deliver_envelope_telemetry(*, clients: ClientSet | None) -> None:
    try:
        finalize_telemetry(clients=clients)
    except BaseException:
        logger.opt(exception=True).warning(
            "exec child: telemetry delivery after a crash envelope failed; "
            "ordinary observation delivery is unfinished; queued records may be lost or land later"
        )


def deliver_run_telemetry(result_path: str, payload: ResultPayload, *, clients: ClientSet) -> None:
    if not delivers_telemetry(payload.kind):
        return
    try:
        finalize_telemetry(clients=clients)
    except BaseException as exc:
        logger.opt(exception=True).warning(
            "exec child: post-run telemetry delivery failed (run outcome: {}); "
            "ordinary observation delivery is unfinished; queued records may be lost or land later",
            payload.kind,
        )

        if rewrites_result_after_delivery_failure(payload.kind):
            write_crashed_result(result_path, exc, code_reached=payload.code_reached)


# meiva:note
# The context the child binds for its request: the host's description of it, joined with the roots
# this process reads once at start (clock, homes, generator and bus), none of which crosses the
# request envelope.
def _request_context(
    request: RequestPayload, *, home: Path, config: object, context: MeivaContext, model: object
) -> MeivaContext:
    from base.clock import SYSTEM_TIMERS, Clock
    from base.clock.configuration import clock_config_from_boot
    from base.config import ConfigBoot

    if not isinstance(config, ConfigBoot):
        raise TypeError("the child's request context needs its booted ConfigBoot")
    rng = context.require_rng()
    return replace(
        MeivaContext.from_description(
            request.context,
            original_incarnation=request.incarnation,
            clients=context.clients,
            machine=context.require_machine(),
            environ=os.environ,
        ),
        clock_factory=lambda: Clock(clock_config_from_boot(config), timers=SYSTEM_TIMERS),
        meiva_home=home,
        exec_model=model if isinstance(model, str) else None,
        user_home=Path.home(),
        environ=os.environ,
        rng=rng,
        bus_factory=deferred_event_bus(config, rng=rng, timers=SYSTEM_TIMERS),
    )


def run_child(
    request_path: str,
    result_path: str,
    boot_started_at: float,
    *,
    config: object,
    context: MeivaContext,
) -> None:
    child = import_runtime(boot_started_at)
    from agent.execution.protocol import read_request, write_result
    from base.config import ConfigBoot

    if not isinstance(config, ConfigBoot):
        raise TypeError("run_child needs the child's booted ConfigBoot")
    from base.native_process.loaded_commit import LoadedCommit
    from base.paths.home import resolve_meiva_home

    home = resolve_meiva_home()
    deployed_sha = LoadedCommit.capture().sha
    init_logger(
        _agent_id_of(os.environ),
        clients=context.clients,
        machine_reader=context.require_machine().name,
        environ=os.environ,
        home=home,
        deployed_sha=deployed_sha,
    )
    request = read_request(Path(request_path))
    payload = ResultPayload(kind="done")

    birth, overlay = pop_overlay_env()
    from meiva.sdk_surface import process_context

    model = (overlay or {}).get("llm_model", (birth or {}).get("llm_model"))
    process_context.bind_context(
        _request_context(request, home=home, config=config, context=context, model=model)
    )

    framework_overlay_applied = apply_framework_overlay(birth, overlay, config=config, home=home)
    import meiva

    init_logger(
        request.agent_id,
        clients=meiva.context.clients,
        machine_reader=context.require_machine().name,
        environ=os.environ,
        home=home,
        deployed_sha=deployed_sha,
    )
    from meiva.boot import initialize_context

    initialize_context(meiva.context, config=config, clients=meiva.context.clients)
    from meiva.sdk_surface import settings as sdk_settings

    apply_plugin_overlay(birth, overlay)

    def read_agent_default(_domain: str, field: str) -> object:
        return sdk_settings.config_authority().service_field_value(field)

    if framework_overlay_applied:
        from agent.process_boot import apply_per_agent_sdk_disable

        apply_per_agent_sdk_disable(default_reader=read_agent_default)

    from agent.process_boot import apply_per_agent_eval_isolation

    apply_per_agent_eval_isolation(
        agent_id=request.agent_id,
        default_reader=read_agent_default,
        home=home,
    )
    build_state_slot(child, request, home=home)

    if request.timeout_s > 0:
        _arm_watchdog(request.timeout_s)

    try:
        emit_child_boot_timing(child, clients=context.clients, now=time.perf_counter())
    except BaseException as exc:
        write_crashed_result(result_path, exc, code_reached=False)
        deliver_envelope_telemetry(clients=context.clients)
        return
    try:
        run_code(request.code, payload, execution_identity=request.execution_identity)
    except BaseException as exc:
        write_crashed_result(result_path, exc, code_reached=payload.code_reached)
        deliver_envelope_telemetry(clients=context.clients)
        return
    finally:
        _take_result_state_update(child, payload, state_injected=request.state_raw is not None)

    try:
        write_result(Path(result_path), payload)
    except BaseException as write_exc:
        write_crashed_result(result_path, write_exc, code_reached=payload.code_reached)

    deliver_run_telemetry(result_path, payload, clients=context.clients)


# meiva:note
# Release the SDK context only when this process got far enough to import it: a boot failure before
# that point must not turn its crash path into an import of the module that failed to load.
def _unbind_exec_context() -> MeivaContext | None:
    if "meiva.sdk_surface.process_context" not in sys.modules:
        return None
    from meiva.sdk_surface.process_context import unbind_context

    return unbind_context()


def main() -> None:
    boot_started_at = time.perf_counter()
    request_path = os.environ.get("MEIVA_EXEC_REQUEST_FILE")
    result_path = os.environ.get("MEIVA_EXEC_RESULT_FILE")
    if not request_path or not result_path:
        sys.stderr.write(
            "agent.execution.child needs MEIVA_EXEC_REQUEST_FILE and MEIVA_EXEC_RESULT_FILE "
            "in the environment — spawn it via agent.graph.exec._subprocess\n"
        )
        raise SystemExit(2)
    with contextlib.ExitStack() as tracing:
        if os.environ.get("TRACEPARENT"):
            from opentelemetry.context import attach, detach

            from base.telemetry.tracing import exec_parent_context

            _ = tracing.callback(detach, attach(exec_parent_context(os.environ)))
        _run_child_process(request_path, result_path, boot_started_at, tracing=tracing)


def _run_child_process(
    request_path: str, result_path: str, boot_started_at: float, *, tracing: contextlib.ExitStack
) -> None:
    from opentelemetry import trace

    from base.paths.home import resolve_meiva_home

    clients: ClientSet | None = None
    apply_oom_preference(os.environ, OOM_SCORE_ADJ_PATH)
    try:
        line_buffered_output()
        _install_signal_handlers()
        from base.cluster.machine.configured import ConfiguredMachineIdentity
        from base.config import ConfigBoot
        from meiva.boot import derived_clients

        config = ConfigBoot()
        config.boot()
        machine = ConfiguredMachineIdentity(config)
        if trace.get_current_span().get_span_context().is_valid:
            from base.telemetry.otlp.trace_workers import ExecTraceDrain
            from base.telemetry.tracing import build_process_tracer

            provider = build_process_tracer(
                service="meiva.exec",
                machine=machine,
                home=resolve_meiva_home(),
                settings=config.view.observability,
                environ=config.process_environment(),
            )
            if provider is not None:
                trace.set_tracer_provider(provider)
                _ = tracing.callback(ExecTraceDrain(provider.shutdown).close)
                _ = tracing.enter_context(
                    provider.get_tracer("meiva.exec").start_as_current_span(
                        "execute_code", record_exception=False, set_status_on_exception=False
                    )
                )
        clients = derived_clients(config, machine)
        # meiva:note
        # The generator this process reads once at start: the keyed SDK requests a child makes
        # (pin-or-mint idempotency keys) mint through the context's `require_new_id`, and a
        # context that can mint must own a generator.
        context = MeivaContext(
            clients=clients, machine=machine, environ=os.environ, rng=random.SystemRandom()
        )
        run_child(request_path, result_path, boot_started_at, config=config, context=context)
    except BaseException as exc:
        write_crashed_result(result_path, exc)

        deliver_envelope_telemetry(clients=clients)
    finally:
        context = _unbind_exec_context()
        if context is not None and context.clients is not clients:
            context.clients.close()
        if clients is not None:
            clients.close()


def write_crashed_result(
    result_path: str, exc: BaseException, *, code_reached: bool | None = False
) -> None:
    exc_type = type(exc).__name__
    exc_msg = str(exc)[:2000]
    full_traceback = _format_current_traceback(exc)
    envelope: dict[str, object] = {
        "v": 1,
        "kind": "crashed",
        "lifecycle_type": None,
        "exc_type": exc_type,
        "exc_msg": exc_msg,
        "full_traceback": full_traceback,
        "code_reached": code_reached,
        "state_update_error": None,
        "sdk_calls": None,
    }
    try:
        from agent.execution.protocol import ResultPayload as RuntimeResultPayload
        from agent.execution.protocol import write_result as runtime_write_result

        runtime_write_result(
            Path(result_path),
            RuntimeResultPayload(
                kind="crashed",
                exc_type=exc_type,
                exc_msg=exc_msg,
                full_traceback=full_traceback,
                code_reached=code_reached,
            ),
        )
        return
    except BaseException:
        try:
            write_stdlib_envelope(result_path, envelope)
        finally:
            logger.opt(exception=True).warning(
                "exec child: the result envelope writer failed; fell back to the stdlib writer"
            )


def write_stdlib_envelope(result_path: str, envelope: dict[str, object]) -> None:
    path = Path(result_path)
    fd: int | None = None
    try:
        data = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with contextlib.suppress(OSError):
            path.chmod(0o600)
        result_file = os.fdopen(fd, "wb")
        fd = None
        with result_file:
            result_file.write(data)
    except BaseException as write_exc:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            path.unlink()

        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(
                "exec child could not write crash result envelope: "
                f"{type(write_exc).__name__}: {write_exc}\n"
            )
            sys.stderr.flush()
        logger.opt(exception=True).warning(
            "exec child: the stdlib crash envelope write failed; the parent sees no result envelope"
        )


def _format_current_traceback(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


# meiva:note
# Blocks on the host's end of the control pipe for the life of the process. The host spawns
# this process with a pipe on stdin and keeps the write end until it has reaped it, so
# end-of-file means the host is gone (or is closing a reaped child) and this process group
# dies; a process that is not a group leader kills only itself, never the host's group. The
# thread never stops or joins: its only exit is the kill, and the interpreter does not wait
# for a daemon thread.
class _HostDeathWatch(threading.Thread):
    def __init__(self, control: int) -> None:
        super().__init__(name="exec-host-death-watch", daemon=True)
        self._control = control

    def run(self) -> None:
        with contextlib.suppress(OSError):
            while os.read(self._control, 4096):
                pass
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
    _HostDeathWatch(control).start()


def run_as_entry() -> None:
    die_with_host()
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()


if __name__ == "__main__":
    run_as_entry()
