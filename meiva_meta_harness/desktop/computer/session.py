"""Event-loop-owned desktop leases and per-caller observation state."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from math import ceil
from pathlib import Path
from typing import Literal, NamedTuple
from uuid import UUID
from weakref import WeakValueDictionary

from base.clock import Deadline, Timers
from base.host.boundary.fields import optional_float_field
from base.host.boundary.json_values import is_object_dict
from base.log import logger
from meiva_meta_harness.host.permissions_helper.client import (
    PermissionsHelperError,
    UserAbortError,
)

from .ax_ids import AgentAxSession, AxSession
from .ax_tools import frontmost_pid, resolve_tree_pid
from .batch import MAX_BATCH_S, TIME_UP, Batch, BatchRun, ToolStep, WaitStep, read_steps
from .config import DEFAULT_LEASE_S, ComputerUseConfig
from .errors import ComputerUseError
from .execute import execute_tool, snapshot_options
from .input import background_window
from .ocr import OcrCache
from .screen import DesktopHelper, app_name, measured_tool_scale

NOT_HOLDER = "not the holder"
_RELEASED = "control released during the action"
# How the error of a call begins when the user, or a forced release, took control back during it.
CONTROL_LOST = (f"{UserAbortError.__name__}:", f"{ComputerUseError.__name__}: {_RELEASED}")
# Keep recent full-screen OCR results across turns without retaining the fleet's entire history.
_OCR_AGENTS = 64
# The signed helper validates the complete label before displaying it.
_OVERLAY_LABEL_LIMIT = 160


class Access(Enum):
    READ = auto()
    APP = auto()
    SCREEN = auto()
    RELEASE = auto()


_READS = frozenset(
    {
        "snapshot",
        "find_text",
        "list_apps",
        "list_windows",
        "window_info",
        "session_info",
        "frontmost_app",
        "cursor_position",
        "clipboard_read",
        "ax_tree",
    }
)


def _batch_access(args: dict[str, object]) -> Access:
    """The widest access of its steps."""
    steps = (step for step in read_steps(args) if isinstance(step, ToolStep))
    needed = {access_for(step.tool, step.args) for step in steps}
    return next((a for a in (Access.SCREEN, Access.APP) if a in needed), Access.READ)


def access_for(tool: str, args: dict[str, object]) -> Access:
    """Classify once on both sides of forwarding. Only known background actions can share."""
    if tool in _READS:
        return Access.READ
    if background_window(tool, args) is not None:
        return Access.APP
    if tool == "release_control":
        return Access.RELEASE
    if tool == "batch":
        return _batch_access(args)
    if tool == "ax_act":
        element = args.get("id")
        action = args.get("action")
        background = action in ("press", "set_value", "select_text") or (
            action == "perform_action" and args.get("native_action") != "AXRaise"
        )
        if (
            background
            and isinstance(element, str)
            and element.startswith("e")
            and element[1:].isdigit()
        ):
            return Access.APP
    return Access.SCREEN


class AppProcess(NamedTuple):
    """The app that an app lease covers. Its name is only there to be shown."""

    pid: int
    name: str | None  # None until the helper is asked


def app_for(
    tool: str, args: dict[str, object], access: Access, ax: AgentAxSession
) -> AppProcess | None:
    """The one app an app-scoped call acts on; None for every other call.

    An `ax_act` acts on the app its caller read last, and other background input on its window's.
    A batch may mix them only within one app, because it has one lease."""
    if access is not Access.APP:
        return None
    steps = read_steps(args) if tool == "batch" else (ToolStep(tool, args),)
    windows = [background_window(s.tool, s.args) for s in steps if isinstance(s, ToolStep)]
    table = ax.current() if None in windows else None
    pids = {window.pid for window in windows if window is not None}
    if table is not None:
        pids.add(table.pid)
    if len(pids) > 1:
        raise ComputerUseError(
            "the background steps of a batch must all act on one app, but these act on pids "
            f"{', '.join(map(str, sorted(pids)))}: send one batch for each app"
        )
    return AppProcess(pids.pop(), None if table is None else table.app)


@dataclass(frozen=True)
class Caller:
    agent_id: UUID | None
    alias: int | None = None
    label: str | None = None
    source_host: str | None = None

    def display(self) -> str:
        name = f"#{self.alias}" if self.alias is not None else self.label
        identity = str(self.agent_id) if self.agent_id else "anonymous"
        details = [self.label] if self.alias is not None and self.label else []
        if name:
            details.append(identity)
        if self.source_host:
            details.append(f"from {self.source_host}")
        return (name or identity) + (f" ({', '.join(details)})" if details else "")


@dataclass(frozen=True)
class LeaseHolder:
    caller: Caller
    app_name: str | None
    pid: int | None
    expires_at: float

    def scope(self) -> str:
        return "screen" if self.pid is None else f"app {self.app_name} (pid={self.pid})"

    def overlay_name(self) -> str:
        c = self.caller
        parts = [f"#{c.alias}"] if c.alias is not None else []
        if c.source_host:
            if not parts:
                parts.append(c.label or str(c.agent_id)[:8])
            parts.append(c.source_host)
        elif c.label:
            parts.append(c.label)
        name = " · ".join(parts) or str(c.agent_id)[:8]
        return name if self.pid is None else f"{name} ({self.app_name})"


class ControlLeases:
    """None denotes the screen. A PID denotes one app. Check and reserve without yielding."""

    def __init__(
        self, timers: Timers, lease_s: float = DEFAULT_LEASE_S, host: str | None = None
    ) -> None:
        self.timers = timers
        self.lease_s = lease_s
        self.host = host
        self._held: dict[int | None, LeaseHolder] = {}
        self._pending: dict[int | None, LeaseHolder] = {}

    def held(self) -> dict[int | None, LeaseHolder]:
        now = self.timers.monotonic()
        self._held = {key: h for key, h in self._held.items() if h.expires_at > now}
        return self._held

    def active(self) -> dict[int | None, LeaseHolder]:
        if None in self._pending:
            return dict(self._pending)
        return self.held() | self._pending

    @property
    def holder(self) -> UUID | None:
        screen = self.active().get(None)
        return screen.caller.agent_id if screen else None

    def peers(self, caller: Caller) -> list[LeaseHolder]:
        return [h for h in self.active().values() if h.caller.agent_id != caller.agent_id]

    def check(self, conflicts: list[LeaseHolder]) -> None:
        if not conflicts:
            return
        now = self.timers.monotonic()
        where = f" on host {self.host}" if self.host else ""
        owners = ", ".join(
            f"{h.scope()} held by {h.caller.display()} (idle TTL {max(0, ceil(h.expires_at - now))}s remaining)"
            for h in conflicts
        )
        people = ", ".join(dict.fromkeys(h.caller.display() for h in conflicts))
        raise ComputerUseError(
            f"screen busy{where}: {owners}. Coordinate with {people} or wait for release_control / idle expiry."
        )

    def candidate(self, caller: Caller, app: AppProcess | None) -> LeaseHolder:
        """The lease `caller` needs for `app`, or for the screen without one. Raises while a peer's
        lease conflicts."""
        if None in self.active():
            app = None  # Whoever has the screen has every app: a peer conflicts, the caller renews.
        self.check([h for h in self.peers(caller) if app is None or app.pid == h.pid])
        name, pid = (None, None) if app is None else (app.name, app.pid)
        return LeaseHolder(caller, name, pid, self.timers.monotonic() + self.lease_s)

    def start(self, lease: LeaseHolder) -> None:
        self._pending[lease.pid] = lease

    def require_pending(self, lease: LeaseHolder) -> None:
        if self._pending.get(lease.pid) is not lease:
            raise ComputerUseError(_RELEASED)

    def finish(self, lease: LeaseHolder, *, success: bool) -> None:
        # A user stop revokes even an in-flight call. Preserve any native error.
        if success:
            self.require_pending(lease)
        elif self._pending.get(lease.pid) is not lease:
            return
        del self._pending[lease.pid]
        if success:
            if lease.pid is None:
                self._held.clear()
            self._held[lease.pid] = replace(
                lease, expires_at=self.timers.monotonic() + self.lease_s
            )

    def release(self, agent_id: UUID | None, *, force: bool = False) -> list[UUID]:
        active = self.active()
        released = [
            h.caller.agent_id
            for h in active.values()
            if h.caller.agent_id is not None and (force or h.caller.agent_id == agent_id)
        ]
        for table in (self._held, self._pending):
            for key, h in tuple(table.items()):
                if force or h.caller.agent_id == agent_id:
                    del table[key]
        return list(dict.fromkeys(released))


@dataclass
class Admission:
    """What a call holds while it runs."""

    lease: LeaseHolder | None = None
    tree_pid: int | None = None
    changed: bool = True  # a batch in which no action completed clears it, and keeps no lease


# meiva:note
# One audited action: outcome, error and result.
Verdict = tuple[str, str | None, dict[str, object] | None]


# meiva:note
# What the audit made of a verdict. Encoding a snapshot's image can still turn it into an error.
class Recorded(NamedTuple):
    error: str | None
    body: dict[str, object] | None
    image: bytes | None = None


# Emits the one audit event of an executed tool. It may call the helper, so it runs in a thread.
Recorder = Callable[[str, dict[str, object], Verdict], Recorded]


# meiva:note
# What the tools of one call share: who runs them, that caller's observations, and where captures go.
@dataclass(frozen=True)
class _ToolContext:
    helper: DesktopHelper
    caller: Caller
    ax: AgentAxSession
    ocr: OcrCache
    stamp: str
    home: Path
    swiftc: str | None


def _error_text(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def hide_badge(helper: DesktopHelper) -> None:
    try:
        helper.indicator_stop()
    except (PermissionsHelperError, OSError) as e:
        logger.warning(f"[computer-mcp] capture indicator not stopped, its lease will expire: {e}")


def _overlay(helper: DesktopHelper, leases: list[LeaseHolder], now: float) -> None:
    try:
        if leases:
            scope: Literal["screen", "app"] = "screen" if leases[0].pid is None else "app"
            label = "Meiva · " + ", ".join(h.overlay_name() for h in leases)
            ttl = max(1.0, max(h.expires_at for h in leases) - now)
            helper.overlay_show(label=label[:_OVERLAY_LABEL_LIMIT], ttl_seconds=ttl, scope=scope)
        else:
            helper.overlay_hide()
    except (PermissionsHelperError, OSError) as e:
        logger.warning(f"[computer-mcp] control overlay unavailable: {e}")
    if not leases:
        hide_badge(helper)


def _float_field(record: dict[str, object], key: str) -> float:
    value = optional_float_field(record, key)
    if value is None:
        raise TypeError(f"{key} is not a number")
    return value


@dataclass
class DesktopState:
    """Only the event loop updates shared ownership, mouse state and display measurements."""

    screen: ControlLeases
    ax_session: AxSession = field(default_factory=AxSession)
    ocr_cache: dict[UUID | None, OcrCache] = field(default_factory=dict[UUID | None, OcrCache])
    pointer: tuple[float, float] | None = None
    scale: float | None = None
    mouse_holder: UUID | None = None
    _callers: WeakValueDictionary[UUID | None, asyncio.Lock] = field(
        default_factory=WeakValueDictionary[UUID | None, asyncio.Lock]
    )
    _walks: dict[asyncio.Event, int | None] = field(default_factory=dict[asyncio.Event, int | None])
    _mouse_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _overlay_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _overlay_leases: list[LeaseHolder] = field(default_factory=list[LeaseHolder])
    _expiry: asyncio.TimerHandle | None = None
    _refresh_tasks: set[asyncio.Task[None]] = field(default_factory=set[asyncio.Task[None]])

    @classmethod
    def create(cls, config: ComputerUseConfig, *, timers: Timers, host: str | None) -> DesktopState:
        return cls(screen=ControlLeases(timers, config.computer_use_lease_s, host))

    def caller_lock(self, agent_id: UUID | None) -> asyncio.Lock:
        return self._callers.setdefault(agent_id, asyncio.Lock())

    def _ocr_for(self, agent_id: UUID | None) -> OcrCache:
        cache = self.ocr_cache.pop(agent_id, None)
        if cache is None:
            cache = OcrCache()
        self.ocr_cache[agent_id] = cache
        if len(self.ocr_cache) > _OCR_AGENTS:
            del self.ocr_cache[next(iter(self.ocr_cache))]
        return cache

    async def sync_overlay(self, helper: DesktopHelper) -> None:
        """Show every lease in force now, also those of calls that still run."""
        async with self._overlay_lock:
            if self._expiry is not None:
                self._expiry.cancel()
                self._expiry = None
            leases = self._overlay_leases = list(self.screen.active().values())
            now = self.screen.timers.monotonic()
            # The helper's watchdog hides the last label. Refresh earlier when only
            # part of a shared label expires while all agents are idle.
            deadlines = {h.expires_at for h in leases if h.expires_at > now}
            if len(deadlines) > 1:
                loop = asyncio.get_running_loop()
                self._expiry = loop.call_later(min(deadlines) - now, self._refresh, helper)
            await asyncio.to_thread(_overlay, helper, leases, now)

    def _refresh(self, helper: DesktopHelper) -> None:
        task = asyncio.create_task(self.sync_overlay(helper))
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    async def stop_refresh(self) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
        for task in self._refresh_tasks:
            _ = task.cancel()
        await asyncio.gather(*self._refresh_tasks, return_exceptions=True)

    def track_effects(
        self,
        tool: str,
        args: dict[str, object],
        result: dict[str, object],
        ocr: OcrCache,
        ax: AgentAxSession,
    ) -> None:
        self.scale = measured_tool_scale(
            tool, args, result, self.scale, ocr.get("scale"), ax.visual_scale
        )
        if tool == "click_text":
            self.pointer = (_float_field(result, "x"), _float_field(result, "y"))
        if "frame" in args:
            return
        if tool in {"click", "move"} or (
            tool in {"scroll", "mouse_down", "mouse_up"} and "x" in args and "y" in args
        ):
            self.pointer = (_float_field(args, "x"), _float_field(args, "y"))
        elif tool == "drag":
            self.pointer = (_float_field(args, "end_x"), _float_field(args, "end_y"))

    def track_mouse_hold(self, tool: str, agent_id: UUID | None, result: dict[str, object]) -> None:
        if result.get("auto_released"):
            self.mouse_holder = None
        if tool == "mouse_down" and agent_id is not None:
            self.mouse_holder = agent_id
        elif tool == "mouse_up":
            self.mouse_holder = None

    async def release_held_mouse(self, helper: DesktopHelper, why: str) -> dict[str, object]:
        holder = self.mouse_holder
        try:
            released = (await asyncio.to_thread(helper.mouse_release_all))["released"]
        except (PermissionsHelperError, OSError) as e:
            logger.error(
                f"[computer-mcp] could not release the mouse button held for agent {holder} ({why}): {e}"
            )
            return {"mouse_release_error": str(e)}
        self.mouse_holder = None
        if released:
            logger.warning(
                f"[computer-mcp] released the mouse button held for agent {holder} ({why}): {released}"
            )
        return {"mouse_released": released}

    @asynccontextmanager
    async def _tree_walk(
        self,
        helper: DesktopHelper,
        caller: Caller,
        tool: str,
        args: dict[str, object],
        ax: AgentAxSession,
    ) -> AsyncGenerator[int | None]:
        # Never serialize readers. A snapshot always pins the frontmost process, which could
        # change before its walk. Pin an ax_tree selector only when it could replace a peer
        # app's raw IDs. Register the walk before yielding to native IO.
        pinned = None
        if tool == "snapshot":
            pinned = await asyncio.to_thread(frontmost_pid, helper)
        elif any(h.pid is not None for h in self.screen.peers(caller)):
            pinned = await asyncio.to_thread(resolve_tree_pid, helper, args, ax)
        if pinned is not None:
            self.screen.check([h for h in self.screen.peers(caller) if h.pid == pinned])
        target = args.get("target")
        pid = target.get("pid") if is_object_dict(target) else None
        done = asyncio.Event()
        self._walks[done] = pid if isinstance(pid, int) else pinned
        try:
            yield pinned
        finally:
            del self._walks[done]
            done.set()

    async def _walks_over(self, pid: int) -> None:
        """Wait for the walks admitted before `pid` was reserved, which can still replace its raw IDs.
        New walks see it as busy."""
        for done, walked in tuple(self._walks.items()):
            if walked is None or walked == pid:
                _ = await done.wait()

    @asynccontextmanager
    async def _admit(
        self,
        helper: DesktopHelper,
        caller: Caller,
        tool: str,
        args: dict[str, object],
        access: Access,
        app: AppProcess | None,
        ax: AgentAxSession,
    ) -> AsyncGenerator[Admission]:
        # A contradictory snapshot is refused here, before the walk's first helper call.
        if tool == "ax_tree" or (tool == "snapshot" and snapshot_options(args).include_ax_tree):
            async with self._tree_walk(helper, caller, tool, args, ax) as pid:
                yield Admission(tree_pid=pid)
            return
        if access is Access.READ:
            yield Admission()
            return
        if app is not None and app.name is None:
            app = AppProcess(app.pid, await asyncio.to_thread(app_name, helper, app.pid))
        lease = self.screen.candidate(caller, app)
        self.screen.start(lease)
        admission = Admission(lease=lease)
        success = False
        try:
            if lease.pid is not None:
                await self._walks_over(lease.pid)
            if tool == "batch":
                # A batch can run for 12 s, so the user sees who has control before its first step.
                await self.sync_overlay(helper)
                # Each step takes its own turn, so a kick never waits for the whole batch.
                yield admission
            else:
                async with self._mouse_turn(helper, caller, tool, lease):
                    yield admission
            success = admission.changed
        except UserAbortError:
            # The helper hid the overlay itself, and the caller now releases all control.
            self._overlay_leases = []
            raise
        finally:
            self.screen.finish(lease, success=success)
            if success or lease in self._overlay_leases:
                await self.sync_overlay(helper)

    @asynccontextmanager
    async def _mouse_turn(
        self, helper: DesktopHelper, caller: Caller, tool: str, lease: LeaseHolder | None
    ) -> AsyncGenerator[None]:
        # A kick concurrent with mouse_down must see and release the button.
        mouse = tool == "mouse_down" or self.mouse_holder is not None
        async with self._mouse_lock if mouse else nullcontext():
            if self.mouse_holder not in (None, caller.agent_id):
                _ = await self.release_held_mouse(
                    helper, f"screen passed to agent {caller.agent_id}"
                )
            self._require_control(lease)
            yield

    def _require_control(self, lease: LeaseHolder | None) -> None:
        if lease is not None:
            self.screen.require_pending(lease)

    async def _perform(
        self, call: _ToolContext, tool: str, args: dict[str, object], *, tree_pid: int | None = None
    ) -> dict[str, object]:
        agent_id = call.caller.agent_id
        result = await asyncio.to_thread(
            execute_tool,
            call.helper,
            tool,
            args,
            agent_id,
            tree_pid=tree_pid,
            pointer=self.pointer,
            scale=self.scale,
            ocr_cache=call.ocr,
            ax_session=call.ax,
            stamp=call.stamp,
            home=call.home,
            swiftc=call.swiftc,
        )
        self.track_effects(tool, args, result, call.ocr, call.ax)
        self.track_mouse_hold(tool, agent_id, result)
        return result

    def _context(
        self, helper: DesktopHelper, caller: Caller, stamp: str, home: Path, swiftc: str | None
    ) -> _ToolContext:
        ax = self.ax_session.for_agent(caller.agent_id)
        return _ToolContext(helper, caller, ax, self._ocr_for(caller.agent_id), stamp, home, swiftc)

    async def run_tool(
        self,
        helper: DesktopHelper,
        tool: str,
        tool_args: dict[str, object],
        caller: Caller,
        access: Access,
        app: AppProcess | None,
        *,
        stamp: str,
        home: Path,
        swiftc: str | None,
    ) -> tuple[dict[str, object] | None, str | None]:
        call = self._context(helper, caller, stamp, home, swiftc)
        try:
            admit = self._admit(helper, caller, tool, tool_args, access, app, call.ax)
            async with admit as admission:
                result = await self._perform(call, tool, tool_args, tree_pid=admission.tree_pid)
        except UserAbortError as e:
            _ = await self.release_control(None, force=True, helper=helper)
            return None, _error_text(e)
        except Exception as e:
            return None, _error_text(e)
        return result, None

    async def run_batch(
        self,
        helper: DesktopHelper,
        batch: Batch,
        caller: Caller,
        access: Access,
        app: AppProcess | None,
        record: Recorder,
        *,
        stamp: str,
        home: Path,
        swiftc: str | None,
    ) -> BatchRun | str:
        """Run a batch under one lease. Returns why instead when it was not let in."""
        call = self._context(helper, caller, stamp, home, swiftc)
        run: BatchRun | None = None
        try:
            admit = self._admit(helper, caller, "batch", {}, access, app, call.ax)
            async with admit as admission:
                run = BatchRun(batch, Deadline.after(self.screen.timers, MAX_BATCH_S))
                await self._run_steps(run, call, admission.lease, record)
                await self._closing_snapshot(run, call, admission.lease, record)
                admission.changed = run.acted
        except Exception as e:
            if isinstance(e, UserAbortError):
                _ = await self.release_control(None, force=True, helper=helper)
            if run is None:
                return _error_text(e)
            run.halt(_error_text(e))
        return run

    async def _run_steps(
        self, run: BatchRun, call: _ToolContext, lease: LeaseHolder | None, record: Recorder
    ) -> None:
        """Run the steps until one fails or time is up. Raises when control was lost."""
        for step in run.batch.steps:
            self._require_control(lease)
            left = run.deadline.left()
            if left is None:
                run.error = TIME_UP
                return
            if isinstance(step, WaitStep):
                await self.screen.timers.asleep(min(step.wait_ms / 1000, left))
                run.completed += 1
                continue
            result: dict[str, object] | None = None
            failure: Exception | None = None
            async with self._mouse_turn(call.helper, call.caller, step.tool, lease):
                try:
                    result = await self._perform(call, step.tool, step.args)
                except Exception as e:
                    failure = e
            if result is not None:
                run.completed += 1
                run.results.append(result)
            error = None if failure is None else _error_text(failure)
            verdict = ("ok" if error is None else "error", error, result)
            _ = await asyncio.to_thread(record, step.tool, step.args, verdict)
            if isinstance(failure, UserAbortError):
                raise failure
            if error is not None:
                run.error = error
                return

    async def _closing_snapshot(
        self, run: BatchRun, call: _ToolContext, lease: LeaseHolder | None, record: Recorder
    ) -> None:
        """Capture as a `snapshot` call would. Its failure does not undo the steps' success.

        Raises when control was lost."""
        wanted = run.closing_snapshot()
        if wanted is None:
            return
        self._require_control(lease)
        if run.deadline.left() is None:
            run.snapshot_skipped = TIME_UP
            return
        look = self._admit(call.helper, call.caller, "snapshot", wanted, Access.READ, None, call.ax)
        verdict: Verdict
        stopped: UserAbortError | None = None
        try:
            async with look as admission:
                body = await self._perform(call, "snapshot", wanted, tree_pid=admission.tree_pid)
            verdict = ("ok", None, body)
        except Exception as e:
            verdict = ("error", _error_text(e), None)
            stopped = e if isinstance(e, UserAbortError) else None
        taken = await asyncio.to_thread(record, "snapshot", wanted, verdict)
        if stopped is not None:
            raise stopped
        run.snapshot, run.image, run.snapshot_error = taken.body, taken.image, taken.error

    async def release_control(
        self,
        agent_id: UUID | None,
        *,
        force: bool,
        helper: DesktopHelper | None,
    ) -> tuple[str, str | None, dict[str, object] | None]:
        async with self._mouse_lock:
            released = self.screen.release(agent_id, force=force)
            if force and released:
                logger.info(f"[computer-mcp] forced release of agents {released}")
            mouse: dict[str, object] = {}
            if (
                helper is not None
                and self.mouse_holder is not None
                and (force or self.mouse_holder == agent_id)
            ):
                mouse = await self.release_held_mouse(helper, "release_control")
        if not force and not released:
            note = (
                " (the mouse button you held was released)" if mouse.get("mouse_released") else ""
            )
            return "error", NOT_HOLDER + note, None
        if helper is not None:
            await self.sync_overlay(helper)
        ids = [str(uid) for uid in released]
        body: dict[str, object] = {
            "released": ids if len(ids) > 1 else next(iter(ids), None),
            "holder": None,
            **mouse,
        }
        if "mouse_release_error" in mouse:
            return "error", f"mouse not released: {mouse['mouse_release_error']}", body
        return "ok", None, body
