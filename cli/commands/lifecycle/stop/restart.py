# meiva:note
# `meiva restart`: stop then start the service tree, or restart agent-host alone.
#
# Hosted agents settle through the agent-host's own SIGTERM exit in the shared stop boundary.
# Explicit force authorizes interrupting resource shutdown. `timeout` bounds the stop leg; the
# start leg launches exactly the named service selection. What a restart refuses, which stop it
# runs and what each leg's result means is `restart_plan`'s; this module runs the legs.

from __future__ import annotations

import subprocess
import sys
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TextIO, assert_never

from base.deploy.lifecycle import status_journal
from base.deploy.lifecycle.home_lifecycle_locks import resource_lock
from base.deploy.lifecycle.host_exit_message import (
    clear_host_exit_message,
    write_host_exit_message,
)
from base.deploy.progress_timeout import GATEWAY_PREFLIGHT_BUDGET_S
from base.host.boundary.untyped import object_of
from base.host.env.bootstrap import CONFIG_FETCH_ENV, CONFIG_FETCH_SKIP
from base.host.env.process_profile import MEIVA_PROCESS_PROFILE_ENV
from base.host.exit_codes import RESTART_DECLINED_EXIT_CODE
from base.host.proc import hosting_exec_domain, run_bounded
from base.native_process.root_control.client import RootClient
from base.native_process.root_control.ipc import ResponsePayload
from base.paths.home import home_checkout_error
from base.sessions.env_forwarding import managed_service_env
from base.sessions.hosting import hosting_supervised_session
from base.telemetry import EventPipeline
from cli.commands import _repo
from cli.commands.converge.spec import ConvergeStep
from cli.commands.data_plane.stop_waits import deadline_after
from cli.commands.lifecycle import root_driver, root_readiness, start
from cli.commands.lifecycle.root_control.snapshot import RootSnapshot, RootStopTarget, root_units
from cli.commands.lifecycle.start import readiness_preflight
from cli.commands.lifecycle.stop import execute_stop, prepare_stop, refuse_hosted_stop
from cli.commands.lifecycle.stop.choices import StopRequest
from cli.commands.lifecycle.stop.execute import StopEnvironment
from cli.commands.lifecycle.stop.restart_plan import (
    AGENT_HOST,
    NO_ROOT_REFUSAL,
    Continue,
    Finish,
    Leg,
    RestartRequest,
    budget_line,
    missing_unit_refusal,
    restart_refusal,
    restart_start_leg,
    restart_stop_request,
    settle_leg,
)
from cli.commands.lifecycle.stop.steps import StopPlan
from cli.database import OperatorDatabaseFactory
from cli.database.lifecycle_audit import operator_lifecycle_audit, record_lifecycle_request
from cli.database.runtime import CommandRuntime
from cli.start_runtime import StartRuntime
from services.supervision.roster.composition import build_services
from services.supervision.roster.service_spec import ServiceSpec, profile_marker


# meiva:note
# Admit the currently executing checkout for a restart of `home`, before any restart effect.
#
# A checkout the home's own `source` forbids is refused before its source is hashed; the
# returned runtime is held through both legs, so a later caller or moving selector cannot
# change what the start leg executes.
def restart_runtime(checkout: Path, *, home: Path) -> StartRuntime:
    if problem := home_checkout_error(checkout, home=home):
        raise ValueError(problem)
    return StartRuntime.admit(checkout)


@dataclass(frozen=True)
class _Admission:
    stop: StopPlan
    request: StopRequest
    env: StopEnvironment
    start: start.StartPreparation
    root_target: RootStopTarget
    pinned: start.PinnedLaunch | None


@dataclass
class _Invocation:
    request: RestartRequest
    runtime: StartRuntime
    command: CommandRuntime
    database_factory: OperatorDatabaseFactory
    producer: Callable[[], EventPipeline]
    # meiva:note
    # The start leg's converge table; `None` is the host's own.
    converge_steps: tuple[ConvergeStep, ...] | None = None
    admitted: _Admission | None = None


def _stop_root_snapshot(command: CommandRuntime) -> RootSnapshot | None:
    snapshot = root_driver.root_status(
        root_driver.root_client(
            command.home, environ=command.config.process_environment(), pid=command.pid
        )
    )
    if snapshot is None:
        root_driver.require_root_absent(command.home)
    else:
        root_driver.require_root_owner(snapshot, helper=command.helper, home=command.home)
    return snapshot


_GATEWAY_ROLE_MISMATCH = 2
_GATEWAY_CONFIG_CHECK = f"""
import sys

from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot

config = ConfigBoot()
config.boot()
if ConfiguredMachineIdentity(config).role() != frozenset(sys.argv[1:]):
    sys.exit({_GATEWAY_ROLE_MISMATCH})
config.ensure_eager()
"""


def _check_gateway_config(prepared: start.StartPreparation, gateway: ServiceSpec) -> None:
    inputs = prepared.launch_inputs
    environ = managed_service_env(inputs.service_path, environ=inputs.environment)
    if (profile := profile_marker(gateway)) is not None:
        environ[MEIVA_PROCESS_PROFILE_ENV] = profile
    environ["MEIVA_HOME"] = str(inputs.home)
    environ[CONFIG_FETCH_ENV] = CONFIG_FETCH_SKIP
    argv = [
        str(prepared.runtime.interpreter),
        "-B",
        "-c",
        _GATEWAY_CONFIG_CHECK,
        *sorted(prepared.roles),
    ]
    try:
        result = run_bounded(
            argv,
            cwd=prepared.runtime.cwd,
            env=environ,
            capture_output=True,
            timeout=GATEWAY_PREFLIGHT_BUDGET_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("gateway boot configuration check timed out") from exc
    if result.returncode == _GATEWAY_ROLE_MISMATCH:
        raise ValueError(
            f"machine roles changed during restart admission; check {inputs.home / '.env'}"
        )
    if result.returncode != 0:
        raise ValueError(
            f"gateway boot configuration validation failed; check {inputs.home / '.env'}"
        )


def _prepare_restart(run: _Invocation) -> _Admission | int:
    command = run.command
    launch = restart_start_leg(run.request)
    try:
        prepared = start.prepare_start(
            run.database_factory,
            only_services=launch.only_services,
            disabled_services=launch.disabled_services,
            all_services=launch.all_services,
            reconcile=launch.reconcile,
            runtime=run.runtime,
            producer=run.producer,
            command=command,
            converge_steps=run.converge_steps,
        )
        if isinstance(prepared, int):
            return prepared
        roster = start.selected_roster(prepared)
        request = restart_stop_request(run.request, roles=prepared.roles)
        env = StopEnvironment(
            command=command,
            database_factory=run.database_factory,
            producer=run.producer,
            stdin=None,
        )
        plan = prepare_stop(request, env)
        if isinstance(plan, int):
            return plan
        snapshot = _stop_root_snapshot(command)
        live_units = frozenset[str]() if snapshot is None else frozenset(root_units(snapshot))
        omitted = live_units - plan.retained_units - {spec.session for spec in roster}
        if omitted:
            print(
                f"  ✗ the restart would stop units it will not bring back: {', '.join(sorted(omitted))}; "
                "to change the roster, run `meiva stop` followed by `meiva start` with the target selection",
                file=sys.stderr,
            )
            return 1
        gateway = next((spec for spec in roster if profile_marker(spec) == "gateway"), None)
        if gateway is not None:
            _check_gateway_config(prepared, gateway)
        pinned = (
            start.pin_live_launch(prepared, roster, snapshot)
            if snapshot is not None and plan.retained_units.intersection(live_units)
            else None
        )
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"  ✗ start admission preflight failed: {exc}", file=sys.stderr)
        return 1
    return _Admission(plan, request, env, prepared, RootStopTarget(snapshot), pinned)


def _run_leg(leg: Leg, run: _Invocation, retained_children: list[subprocess.Popen[bytes]]) -> int:
    request, runtime, command = run.request, run.runtime, run.command
    match leg:
        case Leg.PROBES:
            # meiva:note
            # Probe the gateway and register the machine BEFORE stopping services: a transient
            # gateway outage or network blip would otherwise leave the host in "services dead,
            # can't start" after the stop below. On failure the host keeps serving.
            return _repo.preflight_probes(run.database_factory(), command=command)
        case Leg.READINESS:
            # meiva:note
            # The read-only local checks of the start leg below. `check_launcher=False`: this
            # start is in-process and never execs `.venv/bin/meiva`; the gate's interpreter
            # check covers the venv seam the session launches actually use.
            return readiness_preflight.preflight_start_readiness(
                runtime.code_root,
                home=command.home,
                check_launcher=False,
                only_services=request.only_services,
                disabled_services=request.disabled_services,
                all_services=request.all_services,
                machine=command.machine,
                host=command.host,
            )
        case Leg.ADMISSION:
            admitted = _prepare_restart(run)
            if isinstance(admitted, int):
                return admitted
            run.admitted = admitted
            return 0
        case Leg.STOP:
            admitted = _admitted(run)
            return execute_stop(
                admitted.stop,
                admitted.request,
                admitted.env,
                retained_children,
                root_target=admitted.root_target,
            )
        case Leg.START:
            admitted = _admitted(run)
            _ = start.check_stand_down(command.home, boot_attempt=False, now=command.clock.now())
            return start.start_prepared(
                admitted.start,
                retained_children=retained_children,
                ready_timeout=request.start_timeout,
                pinned=admitted.pinned,
            )
        case _:
            assert_never(leg)


def _admitted(run: _Invocation) -> _Admission:
    if run.admitted is None:
        raise AssertionError("restart reached stop or start before admission")
    return run.admitted


LegRunner = Callable[[Leg], int]
LegHook = Callable[[Leg, LegRunner], int]


# meiva:note
# How many of the start leg's last printed lines the journal keeps. Enough to span a refusal
# that wraps over several lines, few enough that the journal stays readable.
TAIL_LINES = 20


class _Tail:
    # meiva:note
    # The last few lines a leg printed. The start leg runs in THIS process, so the words of a
    # refusal exist only on the terminal that ran the restart -- an ssh session that is gone by
    # the time anyone asks. This is what lets the journal keep them (task #6036).
    def __init__(self, keep: int = TAIL_LINES) -> None:
        self._lines: deque[str] = deque(maxlen=keep)
        self._pending = ""

    def feed(self, text: str) -> None:
        chunks = (self._pending + text).split("\n")
        self._pending = chunks.pop()
        self._lines.extend(chunks)

    def lines(self) -> list[str]:
        kept = list(self._lines)
        if self._pending:
            kept.append(self._pending)
        return kept


class _Tee:
    # meiva:note
    # Write through to the operator's stream and keep a copy in a `_Tail`.
    def __init__(self, stream: TextIO, tail: _Tail) -> None:
        self._stream = stream
        self._tail = tail

    def write(self, text: str) -> int:
        self._tail.feed(text)
        return self._stream.write(text)

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> object:
        absent = object()
        found = object_of(getattr, self._stream, name, absent)
        if found is absent:
            raise AttributeError(name)
        return found


# meiva:note
# Hold the home lifecycle lock from preflight through start and journal completion.
# A test may wrap each real leg through `legs`.
def run_restart(
    request: RestartRequest,
    *,
    runtime: StartRuntime,
    command: CommandRuntime,
    database_factory: OperatorDatabaseFactory,
    producer: Callable[[], EventPipeline],
    retained_children: list[subprocess.Popen[bytes]],
    legs: LegHook | None = None,
    converge_steps: tuple[ConvergeStep, ...] | None = None,
) -> int:
    run = _Invocation(request, runtime, command, database_factory, producer, converge_steps)
    with resource_lock(
        home=command.home, pid=command.pid, purpose="cli.run_restart", now=command.clock.now()
    ):
        return _run_restart(run, retained_children, legs=legs)


def _run_restart(
    run: _Invocation,
    retained_children: list[subprocess.Popen[bytes]],
    *,
    legs: LegHook | None,
) -> int:
    print(f"[meiva restart] cwd = {run.runtime.code_root}")
    # meiva:note
    # When an outer operation's journal is still running, this restart records phases into it
    # and leaves the finish to that caller (`conclude`).
    home = run.command.home
    # meiva:note
    # The journal's deadline is the restart's stated budget (stop leg, then start readiness): the
    # agent host reads an open restart as an operator's planned stop only before it.
    owns_journal = status_journal.begin(
        home,
        "restart",
        pid=run.command.pid,
        deadline=deadline_after(
            run.command.timers, run.request.timeout + run.request.start_timeout
        ).at,
    )
    print(
        budget_line(
            run.request.timeout, run.request.start_timeout, str(status_journal.status_path(home))
        ),
        flush=True,
    )

    def real_leg(leg: Leg) -> int:
        return _run_leg(leg, run, retained_children)

    for leg in Leg:
        if leg.heading:
            print(leg.heading)
        tail = _Tail()
        with ExitStack() as capture:
            if leg is Leg.START:
                capture.enter_context(redirect_stdout(_Tee(sys.stdout, tail)))
                capture.enter_context(redirect_stderr(_Tee(sys.stderr, tail)))
            with status_journal.phase(home, leg.phase, pid=run.command.pid) as span:
                rc = real_leg(leg) if legs is None else legs(leg, real_leg)
                span.ok = rc == 0
        outcome = settle_leg(leg, rc)
        match outcome:
            case Finish():
                extra: dict[str, object] | None = None
                if leg is Leg.START and rc != 0:
                    outcome, extra = _start_failed(home, outcome, tail)
                return conclude(home, outcome, owns_journal=owns_journal, extra=extra)
            case Continue():
                pass
            case _:
                assert_never(outcome)
    raise AssertionError("the start leg always ends a restart")


# meiva:note
# What a failed start leg leaves in the journal beside its exit code: the words it printed.
#
# The start leg is in-process (`start.cmd_start_body`), so its refusal exists only on the
# terminal that ran the restart. Recording the tail and naming the journal is what makes the
# next occurrence diagnosable without a reproduction (task #6036).
def _start_failed(home: Path, outcome: Finish, tail: _Tail) -> tuple[Finish, dict[str, object]]:
    kept = tail.lines()
    detail = (
        f"the last {len(kept)} line(s) it printed are in {status_journal.status_path(home)}"
        if kept
        else "it printed nothing"
    )
    return (
        replace(outcome, notice=f"  ✗ start leg failed with rc={outcome.rc}; {detail}"),
        {"start_leg_output": kept},
    )


# meiva:note
# End the restart: say why on stderr, close the journal when this restart opened it.
#
# Only the journal's opener closes it. An outer operation's still-running journal (the updater
# wrapping this restart) is left to that caller, so its diagnosis is not clobbered (task #2898).
def conclude(
    home: Path,
    outcome: Finish,
    *,
    owns_journal: bool,
    extra: dict[str, object] | None = None,
) -> int:
    if outcome.notice is not None:
        print(outcome.notice, file=sys.stderr)
    if owns_journal:
        status_journal.finish(home, outcome.rc, error=outcome.error, extra=extra)
    return outcome.rc


def _cmd_restart_body(
    request: RestartRequest,
    *,
    runtime: StartRuntime,
    database_factory: OperatorDatabaseFactory,
    producer: Callable[[], EventPipeline],
    command: CommandRuntime,
    retained_children: list[subprocess.Popen[bytes]],
    converge_steps: tuple[ConvergeStep, ...] | None,
) -> int:
    refusal = restart_refusal(hosting_exec_domain(), hosting_supervised_session(command.home))
    if refusal is not None:
        print(refusal.message, file=sys.stderr)
        return RESTART_DECLINED_EXIT_CODE
    return run_restart(
        request,
        runtime=runtime,
        command=command,
        database_factory=database_factory,
        producer=producer,
        retained_children=retained_children,
        converge_steps=converge_steps,
    )


def cmd_restart(
    *,
    only_services: tuple[str, ...],
    disabled_services: tuple[str, ...],
    all_services: bool,
    keep_shell_sessions: bool,
    keep_browser: bool,
    restart_extras: bool,
    force: bool,
    timeout: float,
    start_timeout: float,
    message: str | None = None,
    runtime: StartRuntime,
    retained_children: list[subprocess.Popen[bytes]],
    database_factory: OperatorDatabaseFactory,
    producer: Callable[[], EventPipeline],
    command: CommandRuntime,
    converge_steps: tuple[ConvergeStep, ...] | None = None,
) -> int:
    # meiva:note
    # Stop then start the service tree without a confirmation prompt.
    #
    # `runtime` was admitted before this call (`restart_runtime`), so an incompatible caller
    # never reaches the journal and leaves the running generation untouched.
    request = RestartRequest(
        only_services=only_services,
        disabled_services=disabled_services,
        all_services=all_services,
        keep_shell_sessions=keep_shell_sessions,
        keep_browser=keep_browser,
        restart_extras=restart_extras,
        force=force,
        timeout=timeout,
        start_timeout=start_timeout,
        message=message,
    )
    with operator_lifecycle_audit(
        database_factory=database_factory,
        host=command.host_after_config(),
        home=command.home,
        pid=command.pid,
        now=command.clock.now,
    ) as audit:
        code = _cmd_restart_body(
            request,
            runtime=runtime,
            database_factory=database_factory,
            producer=producer,
            command=command,
            retained_children=retained_children,
            converge_steps=converge_steps,
        )
        audit.exited(code)
        return code


def _require_ok(response: ResponsePayload, what: str) -> None:
    if not response["ok"]:
        raise root_driver.RootDriverError(
            f"{what} failed: {response.get('code')}: {response.get('error')}"
        )


# meiva:note
# Admit `meiva restart --only agent-host`: the live root it goes through, or None after the
# refusal is said.
#
# Nothing is built and nothing is asked of the root before this answers, so a host whose settings
# cannot be loaded still reports the plain refusal: no live root on this unit, a root this unit
# does not own (`require_root_owner` raises), or a root that runs no agent-host unit.
def admit_agent_host_restart(command: CommandRuntime, *, timeout: float) -> RootClient | None:
    client = root_driver.root_client(
        command.home,
        environ=command.config.process_environment(),
        pid=command.pid,
        timeout=timeout,
    )
    status = root_driver.root_status(client)
    if status is None:
        print(NO_ROOT_REFUSAL, file=sys.stderr)
        return None
    root_driver.require_root_owner(status, helper=command.helper, home=command.home)
    if (refusal := missing_unit_refusal(tuple(root_units(status)))) is not None:
        print(refusal, file=sys.stderr)
        return None
    return client


# meiva:note
# `meiva restart --only agent-host`: stop agent-host and let its root bring it back.
#
# The scope is agent-host alone, so shell sessions, the browser, the extras, every other service
# and the data plane are outside this operation: there is no keep-or-stop choice to make. The
# operator names the interruption mode and the stop budget. Agent-host settles its own in-flight
# turns on SIGTERM; a unit that outlives the root's stop window is the root's to kill.
#
# Down agent-host through the admitted root `client` (`force_down` only with `force`), then up.
#
# `spec` is the agent-host service whose protocol readiness is waited for, up to
# `start_timeout`.
def restart_agent_host(
    command: CommandRuntime,
    client: RootClient,
    spec: ServiceSpec,
    *,
    force: bool,
    timeout: float,
    start_timeout: float,
    message: str | None = None,
) -> int:
    if force:
        clear_host_exit_message(command.home)
    else:
        write_host_exit_message(command.home, message)
    record_lifecycle_request("force-down" if force else "down", [AGENT_HOST])
    _require_ok(
        client.force_down(AGENT_HOST) if force else client.down(AGENT_HOST),
        f"down {AGENT_HOST}",
    )
    if not force:
        clear_host_exit_message(command.home)
    print(f"  ✓ {AGENT_HOST} stopped")
    record_lifecycle_request("up", [AGENT_HOST])
    fresh = root_driver.root_client(
        command.home,
        environ=command.config.process_environment(),
        pid=command.pid,
        timeout=timeout,
    )
    _require_ok(fresh.up(AGENT_HOST), f"up {AGENT_HOST}")
    waited = root_readiness.wait_for_service_tree(
        (spec,),
        timeout_s=start_timeout,
        home=command.home,
        timers=command.timers,
        environ=command.config.process_environment(),
        pid=command.pid,
    )
    if waited.unready:
        print(f"  ✗ {AGENT_HOST} did not become ready after restart", file=sys.stderr)
        return 1
    print(f"  ✓ {AGENT_HOST} restarted and ready")
    return 0


def cmd_restart_agent_host(
    *,
    force: bool,
    timeout: float,
    start_timeout: float,
    message: str | None = None,
    database_factory: OperatorDatabaseFactory,
    command: CommandRuntime,
) -> int:
    # meiva:note
    # Stop agent-host within `timeout` (force-killing only with `force`), then bring it up and
    # wait up to `start_timeout` for its readiness.
    with operator_lifecycle_audit(
        database_factory=database_factory,
        host=command.host_after_config(),
        home=command.home,
        pid=command.pid,
        now=command.clock.now,
    ) as audit:
        try:
            refuse_hosted_stop(command.home)
            with resource_lock(
                home=command.home,
                pid=command.pid,
                purpose="cli.cmd_restart_agent_host",
                now=command.clock.now(),
            ):
                client = admit_agent_host_restart(command, timeout=timeout)
                if client is None:
                    code = 1
                else:
                    spec = next(
                        spec
                        for spec in build_services(home=command.home)
                        if spec.session == AGENT_HOST
                    )
                    code = restart_agent_host(
                        command,
                        client,
                        spec,
                        force=force,
                        timeout=timeout,
                        start_timeout=start_timeout,
                        message=message,
                    )
        except (RuntimeError, OSError) as exc:
            print(f"  ✗ restart of {AGENT_HOST} incomplete: {exc}", file=sys.stderr)
            code = 1
        audit.exited(code)
        return code
