"""Own direct application children and their ordinary bounded lifecycle.

Children retain the permission ancestry. A known live leader's group receives
stop signals; no durable custody or descendant-closure proof blocks replacement.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import psutil

from base.clock import Clock
from base.host.exit_codes import CODE_BEHIND_MINIMUM_EXIT_CODE
from base.host.runtime_interpreter import LoadedRuntimeIdentity
from base.log import logger
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl
from base.native_process.root_control.ipc import (
    ErrorCode,
    RequestPayload,
    ResponsePayload,
    UnitState,
    Verb,
    error_response,
    ok_response,
)
from services.supervision.meiva_root import intent_store, unit_ledger
from services.supervision.meiva_root.child_process import ChildSpawn, spawn_child
from services.supervision.meiva_root.failure_state import UnitFailureFacts
from services.supervision.meiva_root.intent_store import (
    CallerFacts,
    IntentRecord,
    IntentSource,
    RestartFailure,
    RestartStage,
    UnitIntent,
    caller_facts,
    merge_record_for_boot,
)
from services.supervision.meiva_root.left_behind import LeftBehindMixin
from services.supervision.meiva_root.manifest import (
    ROOT_ID,
    RestartPolicy,
    UnitRegistry,
    UnknownUnitError,
)
from services.supervision.meiva_root.stopping import (
    StoppingMixin,
    SupervisorConfig,
    first_output_line,
    launch_with_fallback,
    note_early_exit,
    rewrite_state,
    rotate_unit_log,
)
from services.supervision.meiva_root.unit_records import (
    Generation,
    HealthSource,
    MetricsSource,
    UnitRuntime,
)

_log = logging.getLogger(__name__)

type ArgvTransform = Callable[[str, Sequence[str]], Sequence[str]]


# meiva:note
# Owns the lifecycle of every unit in one registry. Whole-tree transitions and overlapping
# mutations on the same attach subtree serialize while disjoint subtrees stop or start
# concurrently; `status` is lock-free (one event-loop turn reads a consistent snapshot).
class Supervisor(LeftBehindMixin, StoppingMixin):
    def __init__(
        self,
        registry: UnitRegistry,
        *,
        run_dir: Path,
        clock: Clock,
        root_pid: int,
        environ: Mapping[str, str],
        config: SupervisorConfig | None = None,
        spawn: ChildSpawn | None = None,
        process_control: ProcessControl = SYSTEM_PROCESS_CONTROL,
    ) -> None:
        self._registry = registry
        self._clock = clock
        self._root_pid = root_pid
        # meiva:note
        # The child-process launcher (`None` means the root-owned launcher) and entry
        # environment. `--wiring` may install a launcher or layer launch-env repairs
        # (`set_launch_env`) before `start()`; each manifest overlays its own names.
        self.spawn: ChildSpawn | None = spawn
        self._run_dir = run_dir
        self._log_dir = run_dir / "logs"
        self._config = config if config is not None else SupervisorConfig()
        self._process_control = process_control
        self._environ = environ
        self._launch_env: dict[str, str] = {}
        # meiva:note
        # Opaque launch rewriting from the assembly; None launches the manifest as written.
        self._argv_transform: ArgvTransform | None = None
        # meiva:note
        # Retirement bounds a restart loop; the counting rule lives in `rewrite.note_early_exit`.
        self._rewrite_retire_after = self._config.rewrite_retire_after_failures
        self._units: dict[str, UnitRuntime] = {
            manifest.id: UnitRuntime(manifest=manifest) for manifest in registry.units
        }
        self._init_locks(registry.children_of(ROOT_ID))
        self._started_at: float | None = None
        self._running = False
        self._closed = False
        self._health: HealthSource | None = None
        self._metrics: MetricsSource | None = None
        self._runtime_identity: LoadedRuntimeIdentity | None = None
        self._source_sha: str | None = None
        self._home: Path | None = None
        self._watches: dict[asyncio.Task[None], Generation] = {}
        self._watch_errors: list[BaseException] = []

    def _now(self) -> float:
        return self._clock.now().timestamp()

    @asynccontextmanager
    async def _lock_subtree(self, unit_id: str) -> AsyncGenerator[None]:
        if unit_id == ROOT_ID:
            async with self._lock_tree():
                yield
            return
        async with self._lock_top(self._registry.top_of(unit_id)):
            yield

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Start selected units, preserving recorded operator intent and failures."""
        self._log_dir.mkdir(parents=True, exist_ok=True)
        async with self._lock_tree():
            self._require_admission()
            self._running = True
            self._started_at = self._clock.monotonic()
            for runtime in self._units.values():
                self._boot_intent(runtime)
            await asyncio.gather(
                *(
                    self._start_unit(runtime)
                    for runtime in self._units.values()
                    if runtime.intent is UnitIntent.RUNNING
                )
            )

    async def shutdown(self) -> None:
        """Stop the whole tree (children before parents) and drain the tasks.

        A refused live child keeps its generation, and the units after it
        are still stopped; the refusals are then raised together, before any
        watch is cancelled, so each refused unit's reap is still observed.
        """
        refusals = await self._stop_units()
        if not refusals:
            for task in self._watches:
                task.cancel()
        if self._watches:
            await asyncio.wait(set(self._watches), timeout=self._config.watch_join_timeout_s)
        if self.unfinished_watches:
            _log.warning(
                "root shutdown retains %d unfinished child watches", len(self.unfinished_watches)
            )
        self._clear_completed_watches()
        failures: list[BaseException] = list(refusals)
        try:
            self._raise_watch_error()
        except BaseException as exc:
            failures.append(exc)
        if failures:
            raise BaseExceptionGroup("root shutdown failed", failures)

    # meiva:note
    # Close birth admission and attempt every child's declared stop window wave by wave.
    async def _stop_units(self) -> list[Exception]:
        refusals: list[Exception] = []
        async with self._lock_tree():
            self._closed = True
            self._running = False
            for wave in self._registry.all_stop_waves():
                runtimes = [self._units[unit_id] for unit_id in wave]
                for runtime in runtimes:
                    self._set_intent(
                        runtime, UnitIntent.STOPPED, IntentSource.SELF, caller=runtime.intent_caller
                    )
                errors = await self._stop_wave(runtimes, escalate=False)
                refusals.extend(err for err in errors if err is not None)
        return refusals

    def _clear_completed_watches(self) -> None:
        for runtime in self._units.values():
            if runtime.watch_task is not None and runtime.watch_task.done():
                runtime.watch_task = None

    @property
    def unfinished_watches(self) -> tuple[asyncio.Task[None], ...]:
        """Actual live watcher identities, including refused children still being reaped."""
        return tuple(task for task in self._watches if not task.done())

    def _retain_watch(self, task: asyncio.Task[None], generation: Generation) -> None:
        """Transfer the actual Task synchronously before another generation can replace it."""
        self._watches[task] = generation
        task.add_done_callback(self._watch_completed)

    def _watch_completed(self, task: asyncio.Task[None]) -> None:
        """Retrieve every generation outcome, preserving unknown errors at their original owner."""
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                self._watch_errors.append(error)
                _log.error("root generation watcher failed", exc_info=error)
        self._watches.pop(task)

    def _raise_watch_error(self) -> None:
        if len(self._watch_errors) > 1:
            raise BaseExceptionGroup("root generation watchers failed", self._watch_errors)
        if self._watch_errors:
            raise self._watch_errors[0]

    # ── control verbs ────────────────────────────────────────────────────────

    async def up(self, unit_id: str, *, caller: CallerFacts | None = None) -> dict[str, object]:
        """Ensure a unit and its subtree are running; idempotent per unit."""
        async with self._lock_subtree(unit_id):
            return await self._up_locked(unit_id, caller=caller)

    async def _up_locked(
        self, unit_id: str, *, caller: CallerFacts | None = None
    ) -> dict[str, object]:
        self._require_admission()
        results: list[dict[str, object]] = []
        for member in self._registry.subtree(unit_id):
            runtime = self._units[member]
            self._set_intent(runtime, UnitIntent.RUNNING, IntentSource.OPERATOR, caller=caller)
            if self._is_active(runtime):
                action = "already-running"
            else:
                await self._start_unit(runtime)
                action = "started" if self._is_active(runtime) else "failed"
            results.append(self._unit_result(runtime, action))
        return {"verb": Verb.UP.value, "units": results}

    # meiva:note
    # Stop a unit and its subtree (or `ROOT_ID` for the whole tree) wave by wave.
    async def down(
        self, unit_id: str, *, force: bool = False, caller: CallerFacts | None = None
    ) -> dict[str, object]:
        async with self._lock_subtree(unit_id):
            return await self._down_locked(unit_id, force=force, caller=caller)

    async def _down_locked(
        self, unit_id: str, *, force: bool = False, caller: CallerFacts | None = None
    ) -> dict[str, object]:
        results: list[dict[str, object]] = []
        for wave in self._registry.stop_waves(unit_id):
            runtimes = [self._units[member] for member in wave]
            active = [self._is_active(runtime) for runtime in runtimes]
            for runtime in runtimes:
                self._set_intent(runtime, UnitIntent.STOPPED, IntentSource.OPERATOR, caller=caller)
            errors = [
                err for err in await self._stop_wave(runtimes, force=force) if err is not None
            ]
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise ExceptionGroup(f"root down refused to stop {len(errors)} unit(s)", errors)
            for runtime, was_active in zip(runtimes, active, strict=True):
                results.append(
                    self._unit_result(runtime, "stopped" if was_active else "already-stopped")
                )
        return {"verb": Verb.DOWN.value, "units": results}

    async def restart(
        self, unit_id: str, *, caller: CallerFacts | None = None
    ) -> dict[str, object]:
        """Stop then replace a subtree under one mutation lock.

        A restart means "keep it running, replace it": it never turns a failed
        self-rescue into a stop, and it never rewrites an explicit stop into a
        run unless this verb is that operator word. Each member ends either with
        a fresh active generation or with an explicit `restart_failed` state
        (intent stays running) that the health monitor may retry within
        its finite budget. A member whose stop was refused keeps its old generation
        while the rest of the subtree is still processed; refusals are raised
        together afterwards. Spawn acceptance is not readiness; callers must
        observe the new generation.
        """
        async with self._lock_subtree(unit_id):
            self._require_admission()
            members = self._registry.subtree(unit_id)
            for member in members:
                runtime = self._units[member]
                if runtime.intent is not UnitIntent.RUNNING:
                    self._set_intent(
                        runtime, UnitIntent.RUNNING, IntentSource.OPERATOR, caller=caller
                    )
            refusals: list[Exception] = []
            refused: set[str] = set()
            for wave in self._registry.stop_waves(unit_id):
                runtimes = [self._units[member] for member in wave]
                for runtime, err in zip(runtimes, await self._stop_wave(runtimes), strict=True):
                    if err is not None:
                        refused.add(runtime.manifest.id)
                        refusals.append(err)
                        self._record_restart_failure(runtime, RestartStage.DOWN, str(err))
            results: list[dict[str, object]] = []
            for member in members:
                runtime = self._units[member]
                if member in refused:
                    results.append(self._unit_result(runtime, "refused"))
                    continue
                try:
                    await self._start_unit(runtime)
                except Exception as exc:
                    runtime.last_error = f"restart failed: {exc}"
                    self._record_restart_failure(runtime, RestartStage.UP, str(exc))
                    results.append(self._unit_result(runtime, "failed"))
                    continue
                if self._is_active(runtime):
                    runtime.restart_count += 1
                    results.append(self._unit_result(runtime, "restarted"))
                else:
                    detail = runtime.last_error or "replacement did not start"
                    self._record_restart_failure(runtime, RestartStage.UP, detail)
                    results.append(self._unit_result(runtime, "failed"))
            if len(refusals) == 1:
                raise refusals[0]
            if refusals:
                raise ExceptionGroup(
                    f"root restart refused to stop {len(refusals)} unit(s)", refusals
                )
            return {"verb": Verb.RESTART.value, "units": results}

    async def status(self) -> dict[str, object]:
        """The tree snapshot: structure, health, and restart counters."""
        units: list[dict[str, object]] = []
        restarts_total = 0
        for runtime in self._units.values():
            restarts_total += runtime.restart_count
            entry: dict[str, object] = {
                "id": runtime.manifest.id,
                "attach": runtime.manifest.attach,
                "stop_tier": runtime.manifest.stop_tier,
                "exec": list(runtime.manifest.exec),
                "manifest_digest": runtime.manifest.digest(),
                "restart": runtime.manifest.restart.value,
                "intent": runtime.intent.value,
                "intent_source": runtime.intent_source.value,
                "restart_failed": None
                if runtime.restart_failed is None
                else {
                    "stage": runtime.restart_failed.stage.value,
                    "since": runtime.restart_failed.since,
                    "detail": runtime.restart_failed.detail,
                },
                "state": runtime.state.value,
                "pid": self._pid(runtime),
                "create_time": runtime.generation.identity.birth
                if runtime.generation and runtime.generation.identity
                else None,
                "starttime": runtime.generation.identity.starttime
                if runtime.generation and runtime.generation.identity
                else None,
                "restart_count": runtime.restart_count,
                "last_exit": runtime.last_exit,
                "last_error": runtime.last_error,
                "launch_rewrite": rewrite_state(
                    installed=self._argv_transform is not None, retired=runtime.rewrite_retired
                ),
            }
            units.append(entry)
        own_identity = self.root_identity()
        root: dict[str, object] = {
            "pid": own_identity.pid,
            "create_time": own_identity.birth,
            "starttime": own_identity.starttime,
            "uptime_s": self._clock.monotonic() - self._started_at
            if self._started_at is not None
            else 0.0,
            "unit_count": len(self._units),
            "launch_digest": self._registry.launch_digest,
            "running": self._running,
            "home": str(self._home) if self._home is not None else None,
            "runtime": self._runtime_identity.model_dump(mode="json")
            if self._runtime_identity
            else None,
        }
        if self._source_sha is not None:
            root["source_sha"] = self._source_sha
        snapshot: dict[str, object] = {
            "root": root,
            "units": units,
            "restarts_total": restarts_total,
        }
        if self._health is not None:
            snapshot["health"] = self._health.health_snapshot()
        if self._metrics is not None:
            snapshot["metrics"] = self._metrics.metrics_snapshot()
        return snapshot

    def bind_runtime(
        self, identity: LoadedRuntimeIdentity, *, home: Path, source_sha: str | None
    ) -> None:
        """Deployment wiring binds loaded code once, before any service birth."""
        if self._running or self._runtime_identity is not None:
            raise RuntimeError("root runtime identity is already bound or running")
        if not home.is_absolute() or home.resolve(strict=True) != home:
            raise RuntimeError("root runtime home is not canonical")
        self._home = home
        self._runtime_identity = identity
        self._source_sha = source_sha

    def attach_health(self, source: HealthSource) -> None:
        """Embed the health runner's snapshot in `status()`; absent until wired."""
        self._health = source

    def attach_metrics(self, source: MetricsSource) -> None:
        """Embed the self-check's metrics in `status()`; absent until wired."""
        self._metrics = source

    # meiva:note
    # The native birth of the root process this supervisor serves, captured now.
    def root_identity(self) -> OwnedProcess:
        return OwnedProcess.capture(psutil.Process(self._root_pid))

    def tree_view(self) -> dict[str, object]:
        """Raw per-unit facts for the self-check: `{"root_pid", "units": [...]}`.

        Unlike `status()`, the pid is the generation's *recorded* pid even after
        its process exited (waiting for the watch task) — the self-check
        verifies the tree's claims against the OS, so the claim must stay
        visible; `status()` masks a dead generation's pid to None.
        """
        units: list[dict[str, object]] = [
            {
                "id": runtime.manifest.id,
                "state": runtime.state.value,
                "pid": None if runtime.generation is None else runtime.generation.proc.pid,
            }
            for runtime in self._units.values()
        ]
        return {"root_pid": self._root_pid, "units": units}

    def _runtime(self, unit_id: str) -> UnitRuntime:
        if (runtime := self._units.get(unit_id)) is None:
            raise UnknownUnitError(f"unknown unit {unit_id!r}")
        return runtime

    def health_generation(self, unit_id: str) -> tuple[OwnedProcess, float] | None:
        """The retained native generation and its monotonic launch time."""
        runtime = self._runtime(unit_id)
        generation = runtime.generation
        if generation is None or generation.identity is None:
            return None
        return generation.identity, generation.started_at

    def revival_deferral(self, unit_id: str) -> str | None:
        """Preserve stop/never policy and the code-version gate's permanent refusal."""
        runtime = self._runtime(unit_id)
        if runtime.intent is not UnitIntent.RUNNING:
            return "held down"
        if runtime.manifest.restart is RestartPolicy.NEVER:
            return "policy never"
        if not self._is_active(runtime) and runtime.last_exit == _describe_exit(
            CODE_BEHIND_MINIMUM_EXIT_CODE
        ):
            return "code behind cluster minimum; update required"
        return None

    def unit_failure_facts(self, unit_id: str) -> UnitFailureFacts:
        """The unit's operator intent and recorded replacement failure."""
        runtime = self._runtime(unit_id)
        # meiva:note
        # Absence is read from the generation this supervisor already holds, never from a
        # probe: `_is_active` is the same test every verb here uses, so the fact costs the
        # health round nothing and cannot make the monitor itself the load (task #6345).
        observed_absent = not self._is_active(runtime)
        return UnitFailureFacts(
            intent_running=runtime.intent is UnitIntent.RUNNING,
            restart_failed=runtime.restart_failed,
            last_error=runtime.last_error,
            observed_absent=observed_absent,
            intent_source=runtime.intent_source,
            intent_since=runtime.intent_since,
            intent_caller=runtime.intent_caller,
        )

    async def dispatch(self, request: RequestPayload) -> ResponsePayload:
        """Serve one validated K1 request; business errors become error codes."""
        verb = Verb(request["verb"])
        name = request.get("name")
        try:
            if verb is Verb.STATUS:
                return ok_response(await self.status())
            if name is None:
                # parse_request already rejects this shape; kept as a guard so a
                # future verb cannot fall through to a confusing failure.
                return error_response(
                    ErrorCode.INVALID_REQUEST, f"verb {verb.value!r} requires a name"
                )
            caller = caller_facts(request.get("caller"))
            if verb is Verb.UP:
                return ok_response(await self.up(name, caller=caller))
            if verb in {Verb.DOWN, Verb.FORCE_DOWN}:
                return ok_response(
                    await self.down(name, force=verb is Verb.FORCE_DOWN, caller=caller)
                )
            if verb is Verb.RESTART:
                return ok_response(await self.restart(name, caller=caller))
        except UnknownUnitError as exc:
            return error_response(ErrorCode.UNKNOWN_UNIT, str(exc))
        raise AssertionError(f"unhandled verb {verb}")

    # ── internals ────────────────────────────────────────────────────────────

    def _set_intent(
        self,
        runtime: UnitRuntime,
        intent: UnitIntent,
        source: IntentSource,
        *,
        caller: CallerFacts | None = None,
    ) -> None:
        """Record a unit's policy fact and persist it for the next root."""
        runtime.intent = intent
        runtime.intent_source = source
        runtime.intent_caller = caller
        # meiva:note
        # Stamp the intent's age where the intent is set: a stop's age is what
        # decides whether it still counts as a deliberate, owned action (#5611).
        runtime.intent_since = self._now()
        self._write_record(runtime)

    def _write_record(self, runtime: UnitRuntime) -> None:
        record = IntentRecord(
            runtime.intent,
            runtime.intent_source,
            runtime.restart_failed,
            runtime.intent_caller,
            updated_at=self._now(),
        )
        intent_store.write(self._run_dir, runtime.manifest.id, record)

    def _boot_intent(self, runtime: UnitRuntime) -> None:
        """Merge this unit's stored record into a fresh root generation."""
        record = intent_store.read(self._run_dir, runtime.manifest.id)
        merged = merge_record_for_boot(record)
        if merged.note is not None:
            _log.info("unit %s: %s", runtime.manifest.id, merged.note)
        runtime.intent = merged.intent
        runtime.intent_source = merged.source
        runtime.restart_failed = merged.restart_failed
        runtime.intent_caller = None if record is None else record.caller
        runtime.intent_since = self._now() if record is None else record.updated_at
        if record is None or (record.intent, record.source, record.restart_failed) != (
            merged.intent,
            merged.source,
            merged.restart_failed,
        ):
            self._write_record(runtime)

    def _record_restart_failure(
        self, runtime: UnitRuntime, stage: RestartStage, detail: str
    ) -> None:
        """Record one member's failed replacement half; store first, then signal."""
        previous = runtime.restart_failed
        since = previous.since if previous is not None else self._now()
        failure = RestartFailure(stage=stage, since=since, detail=detail)
        runtime.restart_failed = failure
        self._write_record(runtime)
        if previous is None or previous.stage is not stage:
            self._emit_restart_failed(runtime, failure)

    def _clear_restart_failure(self, runtime: UnitRuntime) -> None:
        """Clear a recorded failure once a fresh generation proved it gone."""
        previous = runtime.restart_failed
        if previous is None:
            return
        runtime.restart_failed = None
        self._write_record(runtime)
        self._emit_restart_cleared(runtime, previous)

    @staticmethod
    def _emit_restart_failed(runtime: UnitRuntime, failure: RestartFailure) -> None:
        try:
            logger.warning(
                "unit {unit} replacement failed at its {stage} half — explicit failure state "
                "recorded; intent stays running and the health monitor has a finite automatic restart budget",
                event="root_restart_failed",
                unit=runtime.manifest.id,
                stage=failure.stage.value,
                detail=failure.detail,
            )
        except Exception:
            # Fan-out may lag or fail; the record is already stored, so never
            # let a signal failure corrupt the transition that produced it.
            _log.exception("unit %s: restart-failure event fan-out failed", runtime.manifest.id)

    def _emit_restart_cleared(self, runtime: UnitRuntime, failure: RestartFailure) -> None:
        try:
            logger.info(
                "unit {unit} replacement succeeded — failure state cleared after "
                "{failed_for_s:.0f}s",
                event="root_restart_cleared",
                unit=runtime.manifest.id,
                failed_for_s=max(0.0, self._now() - failure.since),
            )
        except Exception:
            _log.exception("unit %s: restart-cleared event fan-out failed", runtime.manifest.id)

    async def _start_unit(self, runtime: UnitRuntime) -> None:
        """Spawn a stopped unit; a spawn failure is recorded, never raised.

        A fresh active generation is the only proof that a recorded replacement
        failure is gone, so success clears it on every activation path.
        """
        if self._is_active(runtime):
            return
        await self._clear_left_behind(runtime)
        try:
            await self._spawn(runtime)
        except OSError as exc:
            runtime.state = UnitState.STOPPED
            runtime.last_error = f"spawn failed: {exc}"
            _log.error("unit %s failed to start: %s", runtime.manifest.id, exc)
            return
        self._clear_restart_failure(runtime)

    # meiva:note
    # Base environment handed to every spawned unit before `manifest.env` overlays names.
    def launch_environ(self) -> dict[str, str]:
        return dict(self._environ) | self._launch_env

    # meiva:note
    # Pre-start launch environment defaults/repairs from `--wiring`; `manifest.env` still wins.
    def set_launch_env(self, env: Mapping[str, str]) -> None:
        if self._running:
            raise RuntimeError("root launch environment cannot change while running")
        self._launch_env = dict(env)

    # meiva:note
    # The assembly owns the decision; no platform name or ambient config enters this file.
    def set_argv_transform(self, transform: ArgvTransform | None) -> None:
        self._argv_transform = transform

    # meiva:note
    # The assembly owns the policy; this counts -- kept beside `set_argv_transform`.
    def set_rewrite_retire_after(self, failures: int) -> None:
        if failures < 1:
            raise ValueError("rewrite retirement needs at least one failure")
        self._rewrite_retire_after = failures

    def _unit_log_path(self, unit_id: str) -> Path:
        return self._log_dir / unit_id / "output.log"

    async def _spawn(self, runtime: UnitRuntime) -> None:
        """Fork+exec one fresh generation of `runtime`.

        The caller holds the mutation lock. Each child leads its own process
        group in root's session, preserving permission ancestry. The group
        is the stop scope (see `_stop_posix_generation`). `close_fds=True`
        keeps the instance lock out of the child tree.
        """
        self._require_admission()
        manifest = runtime.manifest
        # meiva:note
        # One directory per unit (G5): the unit owns its log space, so the rotation
        # policy lives inside it. This is the moment to apply it -- nothing holds the
        # file open between generations.
        log_path = self._unit_log_path(manifest.id)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        rotate_unit_log(
            log_path,
            max_bytes=self._config.unit_log_max_bytes,
            backups=self._config.unit_log_backups,
        )
        log_fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)
        try:
            env = self.launch_environ() | dict(manifest.env)
            launcher = self.spawn or partial(spawn_child, poll_s=self._config.stop_group_poll_s)
            plain = list(manifest.exec)
            argv = (
                self._argv_transform(manifest.id, plain)
                if self._argv_transform is not None and not runtime.rewrite_retired
                else plain
            )
            # meiva:note
            # Where this generation's output starts: the retirement warning quotes from here.
            log_offset = os.lseek(log_fd, 0, os.SEEK_END)
            proc = await launch_with_fallback(
                launcher,
                argv,
                plain,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_fd,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                close_fds=True,
                process_group=0,
            )
        finally:
            os.close(log_fd)
        try:
            identity = OwnedProcess.capture(psutil.Process(proc.pid))
        except psutil.NoSuchProcess:
            identity = None
        runtime.spawn_seq += 1
        generation = Generation(
            proc=proc,
            started_at=self._clock.monotonic(),
            seq=runtime.spawn_seq,
            identity=identity if proc.returncode is None else None,
            rewritten=argv != plain,
            log_offset=log_offset,
        )
        runtime.generation = generation
        runtime.state = UnitState.RUNNING
        runtime.last_error = None
        # meiva:note
        # The receipt is what lets a later root name this process after this one is
        # gone; it is written before the watch starts so no exit path can leave a
        # live process nobody recorded.
        # meiva:link services/supervision/meiva_root/docs/meiva_root.md
        if generation.identity is not None:
            unit_ledger.write(self._run_dir, manifest.id, generation.identity)
        watch = asyncio.create_task(self._watch(runtime, generation))
        self._retain_watch(watch, generation)
        runtime.watch_task = watch
        _log.info("unit %s started (pid %s): %s", manifest.id, proc.pid, " ".join(manifest.exec))

    async def _watch(self, runtime: UnitRuntime, generation: Generation) -> None:
        """Reap one direct child and make an unexpected exit eligible for replacement."""
        try:
            await generation.proc.wait()
        finally:
            returncode = generation.proc.returncode
            if returncode is not None:
                if generation.rewritten:
                    self._rewrite_failed(runtime, generation, returncode)
                if runtime.generation is generation:
                    runtime.last_exit = _describe_exit(returncode)
                    runtime.state = UnitState.STOPPED
                    runtime.generation = None
                    if not generation.closing:
                        runtime.last_error = f"unexpected exit: {runtime.last_exit}"
                        _log.warning(
                            "unit %s (pid %s): %s; output: %s",
                            runtime.manifest.id,
                            generation.proc.pid,
                            runtime.last_error,
                            self._unit_log_path(runtime.manifest.id),
                        )
                    if generation.identity is not None:
                        unit_ledger.clear(
                            self._run_dir, runtime.manifest.id, identity=generation.identity
                        )
                generation.exited.set()

    # meiva:note
    # One rewritten generation ended; the rule and its reasons live in `rewrite.note_early_exit`.
    def _rewrite_failed(
        self, runtime: UnitRuntime, generation: Generation, returncode: int
    ) -> None:
        log_path = self._unit_log_path(runtime.manifest.id)
        outcome = note_early_exit(
            unit_id=runtime.manifest.id,
            returncode=returncode,
            elapsed_s=self._clock.monotonic() - generation.started_at,
            window_s=self._config.rewrite_startup_window_s,
            failures=runtime.rewrite_failures,
            retire_after=self._rewrite_retire_after,
            retired=runtime.rewrite_retired,
            reason=first_output_line(log_path, generation.log_offset),
        )
        runtime.rewrite_failures = outcome.failures
        runtime.rewrite_retired = outcome.retired
        if outcome.warning is not None:
            _log.warning("%s", outcome.warning)

    def _require_admission(self) -> None:
        if self._closed:
            raise RuntimeError("root supervisor admission closed")


def _describe_exit(returncode: int) -> str:
    """Human-readable exit of a child process (signal deaths are negative)."""
    if returncode < 0:
        return f"signal {-returncode}"
    return f"exit {returncode}"
