"""Upstream chrome-devtools-mcp session lifecycle for the shared browser-MCP daemon.

The daemon owns the Unix-socket multiplexer and the per-connection protocol;
this module owns the one upstream session behind it: creating it (raced
against the stop event and the connect timeout), every teardown await
bounded so a wedged child or SDK cleanup can never hold the daemon past the
user's stop budget, and the stop-aware sleep
(`await_stop_or_timeout`) every loop in this family waits on.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import NoReturn

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, REQUEST_TIMEOUT

from base import telemetry
from base.clock import Timers
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.process_lifecycle import ProcessKind, stop_plan
from base.host.env.processes import ProcessHomes, process_environment
from base.log import logger
from base.paths.home import user_home

# meiva:note
# Pinned exact version — do NOT go back to @latest. npx re-resolves @latest on
# every daemon (re)start, so an upstream release can silently break the browser
# MCP overnight: a newer chrome-devtools-mcp raised its engines
# floor to node ^20.19.0 || ^22.12.0 || >=23 while the session's PATH resolved
# node 18 first, and the upstream refused to start ("chrome upstream session is
# down"). An exact pin keeps deploys reproducible; bump it deliberately with a
# verified node version + a real chrome-MCP smoke test.
_UPSTREAM_PACKAGE_NAME = "chrome-devtools-mcp"
UPSTREAM_VERSION = "1.6.0"
UPSTREAM_PACKAGE = f"{_UPSTREAM_PACKAGE_NAME}@{UPSTREAM_VERSION}"

# meiva:note
# Same lean flags as the standalone path used: drop the usage-statistics
# telemetry (and its watchdog subprocess) + the periodic update check.
_LEAN_FLAGS = ["--usageStatistics=false"]

# meiva:note
# A wedged (not dead) upstream call must not hold the serial lock forever and
# freeze every client; bound each upstream request. Generous so a slow real
# navigation never trips it -- only a true hang does.
READ_TIMEOUT = timedelta(seconds=180)

# meiva:note
# The MCP child plan bounds each teardown step. After
# SIGTERM the daemon must exit even when a cleanup step wedges (a stuck upstream
# stack close, a session loop mid-request). A step that overruns is logged and
# shutdown continues — the process exits anyway, so no live resource is ever
# reported as stopped.


class StoppingError(Exception):
    """The stop event fired while the upstream was connecting."""


_SHUTDOWN_STEP_S = stop_plan(ProcessKind.MCP_CHILD).request_grace_s


async def bounded(awaitable: Awaitable[object], what: str) -> None:
    """Await a cleanup step within the MCP child plan's close budget.

    A cleanup step that wedges (a stack close waiting on a stuck child, a
    server close racing a half-dead loop) must not hold the daemon past the
    user's stop budget. On overrun the step is cancelled, the incomplete
    close is logged as such, and shutdown continues.
    """
    try:
        await asyncio.wait_for(awaitable, timeout=_SHUTDOWN_STEP_S)
    except TimeoutError:
        logger.warning(
            "[browser-mcp] {} did not finish within {:.0f}s; continuing shutdown",
            what,
            _SHUTDOWN_STEP_S,
        )


async def bounded_stack_close(stack: AsyncExitStack | None, what: str) -> None:
    """Close an upstream stack within the shutdown budget; a failure is logged, not raised."""
    if stack is None:
        return
    try:
        await bounded(stack.aclose(), what)
    except Exception:
        logger.opt(exception=True).warning(
            "[browser-mcp] {} failed; its child processes may linger until the daemon exits",
            what,
        )


# meiva:note
# Sleep for `timeout` seconds on `timers`, waking early if `stop` is set.
async def await_stop_or_timeout(stop: asyncio.Event, timeout: float, timers: Timers) -> None:
    async with asyncio.TaskGroup() as waiters:
        sleeper = waiters.create_task(timers.asleep(timeout))
        waiter = waiters.create_task(stop.wait())
        try:
            await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            waiter.cancel()


def _upstream_env() -> dict[str, str]:
    return process_environment(
        ProcessKind.MCP_CHILD,
        environ=os.environ,
        homes=ProcessHomes.from_environment(os.environ, user_home=user_home()),
        launch_facts={"CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS": "1"},
    )


def _upstream_args(
    browser_url: str, *, explicit_pages: bool = False, interop: bool = False
) -> list[str]:
    return [
        "--browserUrl",
        browser_url,
        "--allow-unrestricted-paths",
        *_LEAN_FLAGS,
        *(["--experimental-page-id-routing"] if explicit_pages else []),
        *(["--experimental-interop-tools", "--experimental-structured-content"] if interop else []),
    ]


def _npm_cache_roots(env: Mapping[str, str]) -> list[Path]:
    roots: list[Path] = []
    for key in ("NPM_CONFIG_CACHE", "npm_config_cache"):
        if raw := env.get(key):
            candidate = Path(raw).expanduser()
            if candidate not in roots:
                roots.append(candidate)
    default_root = user_home() / ".npm"
    if default_root not in roots:
        roots.append(default_root)
    return roots


def _managed_install_dir(cache_root: Path) -> Path:
    return cache_root / "meiva-upstream" / f"{_UPSTREAM_PACKAGE_NAME}-{UPSTREAM_VERSION}"


def _entry_from_package_dir(pkg_dir: Path) -> Path | None:
    manifest = pkg_dir / "package.json"
    if not manifest.is_file():
        return None
    try:
        data = object_of(json.loads, manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not is_object_dict(data):
        return None
    if data.get("name") != _UPSTREAM_PACKAGE_NAME or data.get("version") != UPSTREAM_VERSION:
        return None
    bin_field = data.get("bin")
    rel: str | None = None
    if isinstance(bin_field, str):
        rel = bin_field
    elif is_object_dict(bin_field):
        candidate = bin_field.get(_UPSTREAM_PACKAGE_NAME)
        if isinstance(candidate, str):
            rel = candidate
    if not rel:
        return None
    try:
        pkg_root = pkg_dir.resolve(strict=True)
        entry = (pkg_root / rel).resolve(strict=True)
    except OSError:
        return None
    if not entry.is_relative_to(pkg_root) or not entry.is_file():
        return None
    return entry


def find_cached_upstream_entry(cache_roots: Sequence[Path]) -> Path | None:
    """Locate the pinned chrome-devtools-mcp entry JS without spawning npm/npx."""
    for root in cache_roots:
        managed_pkg = _managed_install_dir(root) / "node_modules" / _UPSTREAM_PACKAGE_NAME
        if (entry := _entry_from_package_dir(managed_pkg)) is not None:
            return entry
        npx_dir = root / "_npx"
        if npx_dir.is_dir():
            for pkg_dir in sorted(npx_dir.glob(f"*/node_modules/{_UPSTREAM_PACKAGE_NAME}")):
                if (entry := _entry_from_package_dir(pkg_dir)) is not None:
                    return entry
    return None


async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with suppress(ProcessLookupError):
        proc.terminate()
    try:
        _ = await asyncio.wait_for(proc.wait(), timeout=2.0)
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(TimeoutError):
            _ = await asyncio.wait_for(proc.wait(), timeout=2.0)


async def _wait_for_install(
    proc: asyncio.subprocess.Process,
    stop: asyncio.Event,
    *,
    connect_timeout_reader: Callable[[], float],
) -> bytes:
    async with asyncio.TaskGroup() as race:
        wait_task = race.create_task(proc.communicate())
        stop_task = race.create_task(stop.wait())
        try:
            _ = await asyncio.wait(
                {wait_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
                timeout=connect_timeout_reader(),
            )
        finally:
            stop_task.cancel()
        if stop.is_set() or not wait_task.done():
            wait_task.cancel()
    if stop.is_set():
        raise StoppingError
    if wait_task.cancelled():
        raise TimeoutError(f"npm install {UPSTREAM_PACKAGE} timed out")
    _, stderr = wait_task.result()
    return stderr


def _finalize_install(staging: Path, target: Path, returncode: int | None, stderr: bytes) -> Path:
    if returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"npm install {UPSTREAM_PACKAGE} failed (exit {returncode}): {detail}")
    if not target.exists():
        _ = staging.replace(target)
    entry = _entry_from_package_dir(target / "node_modules" / _UPSTREAM_PACKAGE_NAME)
    if entry is None:
        raise RuntimeError(f"installed {UPSTREAM_PACKAGE} at {target} has no valid bin entry")
    return entry


async def install_upstream(
    cache_root: Path,
    env: Mapping[str, str],
    stop: asyncio.Event,
    *,
    connect_timeout_reader: Callable[[], float],
) -> Path:
    """Install the pinned package once into a managed prefix and return its entry JS."""
    npm_bin = shutil.which("npm", path=env.get("PATH"))
    if npm_bin is None:
        raise RuntimeError(f"npm not found on PATH to install {UPSTREAM_PACKAGE}")
    target = _managed_install_dir(cache_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.tmp.", dir=target.parent))
    proc = await asyncio.create_subprocess_exec(
        npm_bin,
        "install",
        "--prefix",
        str(staging),
        "--no-save",
        "--no-audit",
        "--no-fund",
        UPSTREAM_PACKAGE,
        env=dict(env),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stderr = await _wait_for_install(proc, stop, connect_timeout_reader=connect_timeout_reader)
        return _finalize_install(staging, target, proc.returncode, stderr)
    except BaseException:
        await _terminate_proc(proc)
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def upstream_server_params(
    browser_url: str,
    *,
    explicit_pages: bool = False,
    interop: bool = False,
    entry: Path | None = None,
    node: str | None = None,
    env: Mapping[str, str] | None = None,
    cache_roots: Sequence[Path] | None = None,
) -> StdioServerParameters:
    launch_env = _upstream_env() if env is None else dict(env)
    flags = _upstream_args(browser_url, explicit_pages=explicit_pages, interop=interop)
    roots = (
        _npm_cache_roots(os.environ if env is None else env) if cache_roots is None else cache_roots
    )
    resolved_entry = entry if entry is not None else find_cached_upstream_entry(roots)
    node_bin = node if node is not None else shutil.which("node", path=launch_env.get("PATH"))
    if resolved_entry is not None and node_bin is not None:
        return StdioServerParameters(
            command=node_bin,
            args=[str(resolved_entry), *flags],
            env=launch_env,
        )
    return StdioServerParameters(
        command="npx",
        args=["-y", UPSTREAM_PACKAGE, *flags],
        env=launch_env,
    )


async def open_upstream(
    params: StdioServerParameters,
    stop: asyncio.Event,
    *,
    connect_timeout_reader: Callable[[], float],
) -> tuple[ClientSession, AsyncExitStack]:
    stack = AsyncExitStack()
    try:
        read, write = await stack.enter_async_context(stdio_client(params))
        session = await stack.enter_async_context(
            ClientSession(read, write, read_timeout_seconds=READ_TIMEOUT.total_seconds())
        )
        await initialize_until_stop_or_timeout(
            session, stop, connect_timeout_reader=connect_timeout_reader
        )
        return session, stack
    except BaseException:
        # meiva:note
        # The failed connect's stack close is bounded too: a stuck child
        # termination must not wedge the reconnect loop.
        await bounded_stack_close(stack, "upstream stack close after failed connect")
        raise


async def create_upstream(
    browser_url: str,
    stop: asyncio.Event,
    *,
    connect_timeout_reader: Callable[[], float],
    explicit_pages: bool = False,
    interop: bool = False,
    env: Mapping[str, str] | None = None,
    cache_roots: Sequence[Path] | None = None,
    opener: Callable[..., Awaitable[tuple[ClientSession, AsyncExitStack]]] = open_upstream,
) -> tuple[ClientSession, AsyncExitStack]:
    """Create a new chrome-devtools-mcp upstream session.

    Returns (session, stack) — the caller owns the stack and must close it on
    teardown. The stack owns the subprocess + stdio pipes; when aclosed, the
    upstream node child is terminated.

    ``session.initialize()`` is raced against both the configured connect
    timeout and the ``stop`` event: SIGTERM during a hung connect interrupts
    the connect immediately instead of waiting out the full connect timeout.
    """
    launch_env = _upstream_env() if env is None else dict(env)
    roots = (
        _npm_cache_roots(os.environ if env is None else env)
        if cache_roots is None
        else list(cache_roots)
    )
    entry = find_cached_upstream_entry(roots)
    if (
        entry is None
        and roots
        and shutil.which("node", path=launch_env.get("PATH")) is not None
        and shutil.which("npm", path=launch_env.get("PATH")) is not None
    ):
        entry = await install_upstream(
            roots[0], launch_env, stop, connect_timeout_reader=connect_timeout_reader
        )
    return await opener(
        upstream_server_params(
            browser_url,
            explicit_pages=explicit_pages,
            interop=interop,
            entry=entry,
            env=launch_env,
            cache_roots=roots,
        ),
        stop,
        connect_timeout_reader=connect_timeout_reader,
    )


async def initialize_until_stop_or_timeout(
    session: ClientSession, stop: asyncio.Event, *, connect_timeout_reader: Callable[[], float]
) -> None:
    """Run ``session.initialize()`` until it returns, the stop event fires, or
    the configured connect timeout elapses — whichever comes first.

    SIGTERM during a hung connect wins the race immediately instead of waiting
    out the full connect timeout; a timeout cancels the initialize task so the
    failed connect's stack close can tear the child down cleanly.
    """
    async with asyncio.TaskGroup() as race:
        init_task = race.create_task(_initialize_outcome(session))
        stop_task = race.create_task(stop.wait())
        try:
            await asyncio.wait(
                {init_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
                timeout=connect_timeout_reader(),
            )
        finally:
            stop_task.cancel()
        if stop.is_set() or not init_task.done():
            init_task.cancel()
    # meiva:note
    # Raised after the group: an exception leaving the body would arrive wrapped.
    if stop.is_set():
        raise StoppingError
    if init_task.cancelled():
        raise TimeoutError("upstream session.initialize() timed out")
    outcome = init_task.result()
    if outcome is not None:
        raise outcome  # the initialize failure


async def _initialize_outcome(session: ClientSession) -> Exception | None:
    """``session.initialize()``'s failure as a value, so it settles the race instead of
    aborting the group that owns the race's tasks."""
    try:
        await session.initialize()
    except Exception as exc:
        return exc
    return None


async def contained(work: Awaitable[object], what: str) -> None:
    """Run one long-lived helper of the daemon so its failure ends it, never the daemon.

    A helper's task lives in a `TaskGroup` whose first failure would abort the daemon;
    this keeps the older meaning of a helper that dies alone — logged, not fatal.
    """
    try:
        await work
    except Exception:
        logger.exception("[browser-mcp] {} failed", what)


# meiva:note
# Upstream session teardown (a closed stdio stream, MCP `CONNECTION_CLOSED`) means the
# upstream process is gone. `REQUEST_TIMEOUT` is NOT in this family: it only says one
# request outlived the read timeout while the session may be perfectly alive (a slow
# navigation, lighthouse, a trace), so it is judged by `UpstreamGuard`, not by its code.
UPSTREAM_DOWN = (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream)
UPSTREAM_DOWN_MSG = "chrome upstream session is down; restart browser-mcp before continuing"


# meiva:note
# Why a daemon generation ended (the `reason` of the `browser_mcp_exit` event): `stopped` is
# a service stop or update, not a death; `upstream_exited` the upstream process or its
# connection is gone; `probes_unanswered` the watchdog's pings went unanswered in a row;
# `call_timeout_unanswered` a call timed out and the probe after it was silent.
class DeathReason(StrEnum):
    STOPPED = "stopped"
    UPSTREAM_EXITED = "upstream_exited"
    PROBES_UNANSWERED = "probes_unanswered"
    CALL_TIMEOUT_UNANSWERED = "call_timeout_unanswered"


# meiva:note
# One ping's result: `exited` the connection is closed (nothing can answer any more);
# `unanswered` silence, or an error reply, within the timeout.
class ProbeOutcome(StrEnum):
    ANSWERED = "answered"
    EXITED = "exited"
    UNANSWERED = "unanswered"


# meiva:note
# How the upstream is probed. A wedged upstream has no client calling it to notice, so the
# watchdog pings it every `interval_s`. One unanswered ping is NOT proof
# of a wedge: `max_unanswered` unanswered probes in a row are, the later ones coming every
# `retry_s` so a real wedge is found quickly. A closed connection needs no repetition and
# is dead at once. Measured against chrome-devtools-mcp 1.6.0: its protocol layer
# keeps answering pings during a 40 s navigation, a 40 s lighthouse audit (0.12 s worst
# reply) and a 20 s `wait_for` -- tool calls are async behind a mutex that pings bypass --
# so only a stalled node event loop (a long synchronous burst, a stopped process) leaves
# pings unanswered, and 3 timeouts in a row means 50 s of that.
@dataclass(frozen=True)
class ProbePolicy:
    interval_s: float = 30.0
    timeout_s: float = 10.0
    retry_s: float = 10.0
    max_unanswered: int = 3

    # meiva:note
    # The longest a wedge that starts right after an answered ping stays undetected.
    @property
    def worst_case_s(self) -> float:
        retries = self.max_unanswered - 1
        return self.interval_s + self.timeout_s + retries * (self.retry_s + self.timeout_s)


UPSTREAM_PROBE = ProbePolicy()

# meiva:note
# A call that reaches the read timeout is followed by probes (the watchdog's `ProbePolicy`:
# up to `max_unanswered` pings `retry_s` apart, so a node event loop briefly stalled by the
# call's own heavy work gets the same grace as in the watchdog); it fails alone when one is
# answered; the upstream stays in service and the caller sees the error.


# meiva:note
# Say why this daemon generation ends, once, so restarts can be counted by cause: a log
# line and the `browser_mcp_exit` event. `STOPPED` is a stop or an update (expected); every
# other reason is a death launchd answers with a restart.
def report_daemon_exit(reason: DeathReason) -> None:
    stopped = reason is DeathReason.STOPPED
    logger.log("INFO" if stopped else "ERROR", "[browser-mcp] daemon exiting: {}", reason)
    telemetry.emit(
        "telemetry",
        "browser_mcp_exit",
        level="info" if stopped else "error",
        attributes={"reason": str(reason)},
    )


# meiva:note
# One upstream call outlived the read timeout; the upstream itself still answers.
class UpstreamCallTimeoutError(RuntimeError):
    pass


# meiva:note
# The health verdict on the one upstream session behind a daemon generation: what
# counts as dead, why, and when. `dead` is set once, with the first reason.
class UpstreamGuard:
    def __init__(
        self, session: ClientSession, timers: Timers, policy: ProbePolicy = UPSTREAM_PROBE
    ) -> None:
        self._session = session
        self.timers = timers
        self.policy = policy
        self.dead = asyncio.Event()
        self.reason: DeathReason | None = None

    def mark_dead(self, reason: DeathReason) -> None:
        if self.dead.is_set():
            return
        self.reason = reason
        self.dead.set()
        logger.error(
            "[browser-mcp] upstream is unusable ({}); ending this daemon generation", reason
        )

    # meiva:note
    # Probe like the watchdog does after a stall: `max_unanswered` pings `retry_s` apart, the
    # first answer (or a closed connection) settles it; at most
    # `timeout_s + (max_unanswered - 1) * (retry_s + timeout_s)` = 50 s with the production policy.
    async def probe_with_retries(self) -> ProbeOutcome:
        outcome = await self.probe()
        for _ in range(self.policy.max_unanswered - 1):
            if outcome is not ProbeOutcome.UNANSWERED:
                break
            await self.timers.asleep(self.policy.retry_s)
            outcome = await self.probe()
        return outcome

    # meiva:note
    # Ping the upstream once, bounded by the policy's timeout.
    async def probe(self) -> ProbeOutcome:
        try:
            await asyncio.wait_for(self._session.send_ping(), timeout=self.policy.timeout_s)
        except TimeoutError:
            return ProbeOutcome.UNANSWERED
        except UPSTREAM_DOWN:
            return ProbeOutcome.EXITED
        except MCPError as e:
            return ProbeOutcome.EXITED if e.code == CONNECTION_CLOSED else ProbeOutcome.UNANSWERED
        except Exception as e:
            logger.warning("[browser-mcp] upstream probe failed unexpectedly: {!r}", e)
            return ProbeOutcome.UNANSWERED
        return ProbeOutcome.ANSWERED

    # meiva:note
    # Await one upstream request. A failure that makes the session unusable marks it dead and
    # raises `RuntimeError(UPSTREAM_DOWN_MSG)`; a read timeout is judged by `_after_timeout`;
    # any other error propagates unchanged.
    async def request[T](self, what: str, work: Callable[[], Awaitable[T]]) -> T:
        if self.dead.is_set():
            raise RuntimeError(UPSTREAM_DOWN_MSG)
        try:
            result = await work()
        except UPSTREAM_DOWN as e:
            self.mark_dead(DeathReason.UPSTREAM_EXITED)
            raise RuntimeError(UPSTREAM_DOWN_MSG) from e
        except MCPError as e:
            if e.code == CONNECTION_CLOSED:
                self.mark_dead(DeathReason.UPSTREAM_EXITED)
                raise RuntimeError(UPSTREAM_DOWN_MSG) from e
            if e.code == REQUEST_TIMEOUT:
                await self._after_timeout(what, e)
            raise
        return result

    async def _after_timeout(self, what: str, cause: MCPError) -> NoReturn:
        outcome = await self.probe_with_retries()
        if outcome is ProbeOutcome.EXITED:
            self.mark_dead(DeathReason.UPSTREAM_EXITED)
        elif outcome is ProbeOutcome.UNANSWERED:
            self.mark_dead(DeathReason.CALL_TIMEOUT_UNANSWERED)
        if self.dead.is_set():
            raise RuntimeError(UPSTREAM_DOWN_MSG) from cause
        raise UpstreamCallTimeoutError(
            f"{what} did not finish within {READ_TIMEOUT.total_seconds():.0f}s; the browser "
            "itself is still responding, so it was not restarted. The page may be slow or busy: "
            "retry with a lighter operation."
        ) from cause


# meiva:note
# Wait for `dead` or `stop` to fire, cancelling the losing waiter on exit.
async def await_death_or_stop(dead: asyncio.Event, stop: asyncio.Event) -> None:
    async with asyncio.TaskGroup() as waiters:
        dead_task = waiters.create_task(dead.wait())
        stop_task = waiters.create_task(stop.wait())
        try:
            await asyncio.wait({stop_task, dead_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            dead_task.cancel()
            stop_task.cancel()


# meiva:note
# Ping the upstream on the policy's cadence; `max_unanswered` unanswered pings in a row (or a
# closed connection) set `dead` so the daemon exits even when no client is calling.
async def upstream_watchdog(guard: UpstreamGuard, stop: asyncio.Event) -> None:
    unanswered = 0
    while not stop.is_set():
        outcome = await guard.probe()
        if stop.is_set():
            return
        if outcome is ProbeOutcome.EXITED:
            guard.mark_dead(DeathReason.UPSTREAM_EXITED)
            return
        if outcome is ProbeOutcome.ANSWERED:
            unanswered = 0
            wait = guard.policy.interval_s
        else:
            unanswered += 1
            logger.warning(
                "[browser-mcp] upstream ping unanswered ({}/{})",
                unanswered,
                guard.policy.max_unanswered,
            )
            if unanswered >= guard.policy.max_unanswered:
                guard.mark_dead(DeathReason.PROBES_UNANSWERED)
                return
            wait = guard.policy.retry_s
        await await_stop_or_timeout(stop, wait, guard.timers)
