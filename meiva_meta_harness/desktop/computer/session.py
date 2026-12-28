"""Event-loop-owned desktop leases and per-caller observation state."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from math import ceil
from pathlib import Path
from typing import Literal
from uuid import UUID
from weakref import WeakValueDictionary

from base.clock import Timers
from base.host.boundary.fields import optional_float_field
from base.host.boundary.json_values import is_object_dict
from base.log import logger
from meiva_meta_harness.host.permissions_helper.client import (
    PermissionsHelperError,
    UserAbortError,
)

from .ax_ids import AgentAxSession, AxSession
from .ax_tools import frontmost_pid, resolve_tree_pid
from .config import DEFAULT_LEASE_S, ComputerUseConfig
from .errors import ComputerUseError
from .execute import execute_tool, snapshot_options
from .ocr import OcrCache
from .screen import DesktopHelper, measured_tool_scale

NOT_HOLDER = "not the holder"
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


def access_for(tool: str, args: dict[str, object]) -> Access:
    """Classify once on both sides of forwarding. Only known background actions can share."""
    if tool in _READS:
        return Access.READ
    if tool == "release_control":
        return Access.RELEASE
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

    def candidate(self, caller: Caller, access: Access, ax: AgentAxSession) -> LeaseHolder:
        peers = self.peers(caller)
        pid, app = None, None
        if access is Access.APP:
            self.check([h for h in peers if h.pid is None])
            table = ax.current()
            if None not in self.active():
                pid, app = table.pid, table.app
        self.check([h for h in peers if pid is None or pid == h.pid])
        return LeaseHolder(caller, app, pid, self.timers.monotonic() + self.lease_s)

    def start(self, lease: LeaseHolder) -> None:
        self._pending[lease.pid] = lease

    def require_pending(self, lease: LeaseHolder) -> None:
        if self._pending.get(lease.pid) is not lease:
            raise ComputerUseError("control released during the action")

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
        async with self._overlay_lock:
            if self._expiry is not None:
                self._expiry.cancel()
                self._expiry = None
            leases = list(self.screen.held().values())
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

    @asynccontextmanager
    async def _admit(
        self,
        helper: DesktopHelper,
        caller: Caller,
        tool: str,
        args: dict[str, object],
        access: Access,
        ax: AgentAxSession,
    ) -> AsyncGenerator[int | None]:
        # A contradictory snapshot is refused here, before the walk's first helper call.
        if tool == "ax_tree" or (tool == "snapshot" and snapshot_options(args).include_ax_tree):
            async with self._tree_walk(helper, caller, tool, args, ax) as pid:
                yield pid
            return
        if access is Access.READ:
            yield None
            return
        lease = self.screen.candidate(caller, access, ax)
        self.screen.start(lease)
        success = False
        try:
            # A walk admitted before this reservation can still replace the
            # raw IDs. New walks now see this PID as busy.
            if lease.pid is not None:
                for done, pid in tuple(self._walks.items()):
                    if pid is None or pid == lease.pid:
                        await done.wait()
            # A kick concurrent with mouse_down must see and release the button.
            mouse = tool == "mouse_down" or self.mouse_holder is not None
            async with self._mouse_lock if mouse else nullcontext():
                if self.mouse_holder not in (None, caller.agent_id):
                    _ = await self.release_held_mouse(
                        helper, f"screen passed to agent {caller.agent_id}"
                    )
                self.screen.require_pending(lease)
                yield None
                success = True
        finally:
            self.screen.finish(lease, success=success)
        await self.sync_overlay(helper)

    async def run_tool(
        self,
        helper: DesktopHelper,
        tool: str,
        tool_args: dict[str, object],
        caller: Caller,
        access: Access,
        *,
        stamp: str,
        home: Path,
        swiftc: str | None,
    ) -> tuple[dict[str, object] | None, str | None]:
        agent_id = caller.agent_id
        ax = self.ax_session.for_agent(agent_id)
        ocr = self._ocr_for(agent_id)
        try:
            async with self._admit(helper, caller, tool, tool_args, access, ax) as tree_pid:
                result = await asyncio.to_thread(
                    execute_tool,
                    helper,
                    tool,
                    tool_args,
                    agent_id,
                    tree_pid=tree_pid,
                    pointer=self.pointer,
                    scale=self.scale,
                    ocr_cache=ocr,
                    ax_session=ax,
                    stamp=stamp,
                    home=home,
                    swiftc=swiftc,
                )
                self.track_effects(tool, tool_args, result, ocr, ax)
                self.track_mouse_hold(tool, agent_id, result)
        except UserAbortError as e:
            _ = await self.release_control(None, force=True, helper=helper)
            return None, f"{type(e).__name__}: {e}"
        except Exception as e:
            return None, f"{type(e).__name__}: {e}"
        return result, None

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
