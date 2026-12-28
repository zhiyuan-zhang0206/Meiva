# meiva:note
# Per-machine shared chrome-devtools-mcp service: one upstream attached to the shared headed
# Chrome, multiplexed over a Unix socket with serial locking, per-agent page affinity,
# 24h page TTL ledger (`page_lifecycle`), and Chrome tab groups (`tab_groups`).

from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from mcp import ClientSession, types

from base.api_contracts.host.desktop_mcp import (
    DesktopFilePayload,
    DesktopForwardRequest,
    with_host_property,
)
from base.api_contracts.machine_identity import MachineFacts, MachineNameMissing
from base.clock import Clock, Timers
from base.clock.system_zone import system_clock
from base.daemon.shutdown import shutdown_event
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.port_table import FIXED_PORTS
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.log import logger
from base.native_process.loaded_commit import LoadedCommit
from base.paths import (
    chrome_mcp_socket,
    desktop_peer_socket,
    ensure_mcp_socket_parent,
    logs_path,
)
from base.paths.home import user_home
from base.telemetry.process_logging import init_gateway_process
from meiva_meta_harness.desktop.browser import page_lifecycle
from meiva_meta_harness.desktop.browser.mcp_upstream import (
    DeathReason,
    StoppingError,
    UpstreamGuard,
    await_death_or_stop,
    bounded,
    bounded_stack_close,
    contained,
    create_upstream,
    report_daemon_exit,
    upstream_watchdog,
)
from meiva_meta_harness.desktop.browser.page_lifecycle import (
    RENEW_PAGE_TOOL,
    expired_page_reaper,
    renew_agent_page,
    renew_page_tool_dump,
    text_of,
)
from meiva_meta_harness.desktop.browser.shared_chrome import require_allowed, shared_catalog
from meiva_meta_harness.desktop.browser.tab_groups.auto_pin import stop_pinning_new_tab_groups
from meiva_meta_harness.desktop.browser.tab_groups.grouping import (
    AgentTabGroups,
    ExtensionWorker,
    staged_extension_dir,
)
from meiva_meta_harness.desktop.browser.tab_groups.page_registry import PageRegistry
from meiva_meta_harness.desktop.browser.tab_groups.page_store import (
    FileRecordStore,
    FileSelectionStore,
    page_ledger_path,
    selection_path,
)
from meiva_meta_harness.desktop.browser.wire_server import serve_line
from meiva_meta_harness.desktop.mcp_socket_bridge import CONNECT_TIMEOUT_S
from meiva_meta_harness.desktop.peer_forward import (
    DesktopPeerForwarder,
    UnixDesktopPeerForwarder,
    finish_chrome_screenshot_result,
    finish_chrome_upload_result,
    prepare_chrome_screenshot_capture,
    prepare_chrome_upload,
    rewrite_text_blocks,
    split_host_arg,
)
from meiva_meta_harness.desktop.sidecar_launch import (
    SidecarLaunch,
    add_launch_arguments,
    resolve_launch,
)

# meiva:note
# Multi-MB tool results (screenshot / DOM snapshot) fit on one line.
_LINE_LIMIT = 64 * 1024 * 1024

# meiva:note
# Page-management tools change which page a connection owns (or are browser-global)
# and are not re-pinned to the connection's current page before forwarding.
_MANAGEMENT_TOOLS = frozenset({"new_page", "select_page", "close_page", "list_pages"})
_NO_PAGE_MARKER = "No page selected"

# meiva:note
# Active tab line `<id>: <url> [selected]` with optional `key=value` suffixes.
_SELECTED_RE = re.compile(r"^\s*(\d+):.*\[selected\](?:\s+\S+=\S+)*\s*$", re.MULTILINE)


def selected_id(result: types.CallToolResult) -> int | None:
    """The `[selected]` page id in a page-list result, or None on format drift."""
    m = _SELECTED_RE.search(text_of(result))
    return int(m.group(1)) if m else None


# meiva:note
# An int page id from a JSON argument (including integral float), or None.
def _page_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def bound_page_id_required(tool: types.Tool) -> bool:
    required: object = tool.input_schema.get("required")
    return (
        tool.name not in {"select_page", "close_page"}
        and is_object_list(required)
        and "pageId" in required
    )


# meiva:note
# The daemon binds `pageId` to the agent's page, so callers may omit it.
def public_page_schema(tool: types.Tool) -> types.Tool:
    required: object = tool.input_schema.get("required")
    if not bound_page_id_required(tool) or not is_object_list(required):
        return tool
    schema = {**tool.input_schema, "required": [field for field in required if field != "pageId"]}
    return tool.model_copy(update={"input_schema": schema})


# meiva:note
# The upstream's no-page error for a page-scoped call on a connection with no page.
def no_page_result() -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=f"{_NO_PAGE_MARKER}. Open a page first.")],
        is_error=True,
    )


# meiva:note
# Local error when `renew_page` is called without an agent id.
def _renew_requires_agent_result() -> types.CallToolResult:
    return types.CallToolResult(
        content=[
            types.TextContent(type="text", text=f"{RENEW_PAGE_TOOL} requires an agent identity")
        ],
        is_error=True,
    )


_SAVED_SCREENSHOT_RE = re.compile(r"^Saved screenshot to (.+)\.$", re.MULTILINE)
_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,10}$")


def _with_host_schema(tool: dict[str, object]) -> dict[str, object]:
    raw_schema = tool.get("inputSchema")
    schema = (
        with_host_property(raw_schema)
        if is_object_dict(raw_schema)
        else with_host_property({"type": "object"})
    )
    return {**tool, "inputSchema": schema}


def _shot_stamp(pages: PageRegistry) -> str:
    return datetime.fromtimestamp(pages.now(), tz=UTC).strftime("%Y%m%dT%H%M%S%f")


def _unique_shot_path(directory: Path, prefix: str, suffix: str, *, stamp: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    index = 1
    while True:
        candidate = directory / f"{prefix}-{stamp}-{index}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


def _persistent_screenshots_dir(home: Path) -> Path:
    return logs_path(home) / "browser" / "screenshots"


def _can_write_screenshot_path(desired: Path) -> bool:
    if desired.is_symlink():
        return False
    if desired.exists() and (desired.is_dir() or not os.access(desired, os.W_OK)):
        return False
    try:
        desired.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    return desired.parent.is_dir() and os.access(desired.parent, os.W_OK | os.X_OK)


def _resolve_peer_screenshot_dest(
    *,
    home: Path,
    target_home: Path | None,
    capture_target_path: str | None,
    capture_file_ext: str | None,
    stamp: str,
) -> Path:
    ext = (
        capture_file_ext
        if capture_file_ext is not None and _SAFE_EXT_RE.fullmatch(capture_file_ext) is not None
        else ".png"
    )
    desired: Path | None = None
    if capture_target_path is not None:
        if capture_target_path.startswith("~/") and target_home is not None:
            desired = target_home / capture_target_path[2:]
        elif capture_target_path.startswith("/"):
            desired = Path(capture_target_path)
    if desired is not None:
        if not desired.suffix:
            desired = desired.with_suffix(ext)
        if _can_write_screenshot_path(desired):
            return desired
    return _unique_shot_path(_persistent_screenshots_dir(home), "screenshot", ext, stamp=stamp)


def _stage_auto_screenshot(
    result: types.CallToolResult, *, home: Path, stamp: str
) -> types.CallToolResult:
    """Persist chrome-devtools-mcp's >=2 MB temp screenshot under `<home>/logs/browser/screenshots`."""
    if result.is_error:
        return result
    dumped = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    text = text_of(result)
    match = _SAVED_SCREENSHOT_RE.search(text)
    if match is None:
        return result
    raw_path = match.group(1)
    candidate = Path(raw_path)
    try:
        resolved = candidate.resolve(strict=True)
        resolved_tmp = Path(tempfile.gettempdir()).resolve(strict=True)
    except OSError:
        return result
    parent = resolved.parent
    if parent.parent != resolved_tmp or not parent.name.startswith("chrome-devtools-mcp-"):
        return result
    shots_dir = _persistent_screenshots_dir(home)
    saved = _unique_shot_path(shots_dir, "screenshot", resolved.suffix or ".png", stamp=stamp)
    _ = shutil.move(str(resolved), str(saved))
    saved.chmod(0o600)
    with suppress(OSError):
        parent.rmdir()
    rewritten = rewrite_text_blocks(
        dumped,
        lambda body: body.replace(raw_path, str(saved)).replace(str(resolved), str(saved)),
    )
    return types.CallToolResult.model_validate(rewritten)


# meiva:note
# Owns the single upstream session, the serial lock, and the cached tool list.
class ChromeMcpDaemon:
    def __init__(
        self,
        upstream: ClientSession,
        pages: PageRegistry,
        tab_groups: AgentTabGroups,
        guard: UpstreamGuard,
        *,
        home: Path | None = None,
        user_home_dir: Path | None = None,
        local_host: str | None = None,
        forwarder: DesktopPeerForwarder | None = None,
    ) -> None:
        self._upstream = upstream
        self.pages = pages
        self.tab_groups = tab_groups
        self.guard = guard
        self._home = home
        self._user_home_dir = user_home_dir
        self._local_host = local_host
        self._forwarder = forwarder
        self._lock = asyncio.Lock()
        self._tools: dict[str, types.Tool] | None = None
        # meiva:note
        # Set by the guard when the upstream session is judged unusable; run() watches
        # it to terminate this unusable daemon.
        self.dead = guard.dead

    # Forward to upstream under UpstreamGuard; release tab group on close_page.
    async def _call(self, name: str, args: dict[str, object]) -> types.CallToolResult:
        if name == "close_page" and (closing := _page_id(args.get("pageId"))) is not None:
            target_id = await page_lifecycle.target_of_page(self, closing)
            if target_id is not None:
                await self.tab_groups.release_target(target_id)
        return await self.guard.request(
            f"browser tool {name!r}", lambda: self._upstream.call_tool(name, args)
        )

    async def list_tools(self) -> list[dict[str, object]]:
        async with self._lock:
            tools = await self._tool_catalog()
        # meiva:note
        # Daemon-owned tool appended after adapting the upstream tool schema:
        # `chrome-devtools-mcp` has no TTL concept, so `renew_page` is
        # implemented entirely on this side (see `page_lifecycle`).
        catalog = [
            public_page_schema(tool).model_dump(mode="json", by_alias=True, exclude_none=True)
            for tool in shared_catalog(list(tools.values()))
        ] + [renew_page_tool_dump()]
        return [_with_host_schema(entry) for entry in catalog]

    async def _tool_catalog(self) -> dict[str, types.Tool]:
        if self._tools is None:
            listed = await self.guard.request("tool listing", self._upstream.list_tools)
            self._tools = {tool.name: tool for tool in listed.tools}
        return self._tools

    # meiva:note
    # Refuse what the shared Chrome forbids, and an argument the tool's published schema does not
    # name, before anything reaches Chrome. An unknown tool name is left to the upstream to report.
    async def _require_published_arguments(self, name: str, args: dict[str, object]) -> None:
        require_allowed(name, args)
        published = {str(tool["name"]): tool["inputSchema"] for tool in await self.list_tools()}
        if name not in published:
            return
        schema = published[name]
        properties = schema.get("properties", {}) if is_object_dict(schema) else None
        if not is_object_dict(properties):
            raise TypeError(f"browser tool {name!r} publishes no argument properties")
        if unknown := sorted(args.keys() - properties.keys()):
            raise ValueError(f"browser tool {name!r} got unknown argument(s): {', '.join(unknown)}")

    async def _forward_remote(
        self,
        target_host: str,
        name: str,
        args: dict[str, object],
        *,
        agent_id: UUID | None,
    ) -> types.CallToolResult:
        require_allowed(name, args)
        if self._forwarder is None:
            raise RuntimeError("fleet peer forwarding is unavailable on this host")
        send_args = dict(args)
        upload_file: DesktopFilePayload | None = None
        local_upload_path: str | None = None
        capture_ext: str | None = None
        capture_target_path: str | None = None
        requested_shot_path: Path | None = None
        if name == "upload_file":
            send_args, upload_file, local_upload_path = await asyncio.to_thread(
                prepare_chrome_upload, send_args
            )
        elif name == "take_screenshot":
            send_args, capture_ext, capture_target_path, requested_shot_path = (
                prepare_chrome_screenshot_capture(send_args, caller_home=self._user_home_dir)
            )
        reply = await self._forwarder.forward(
            DesktopForwardRequest(
                target_host=target_host,
                service="chrome",
                tool=name,
                args=send_args,
                agent_id=agent_id,
                upload_file=upload_file,
                capture_file_ext=capture_ext,
                capture_target_path=capture_target_path,
            )
        )
        result_dict = dict(reply.result or {})
        if name == "upload_file" and upload_file is not None and local_upload_path is not None:
            result_dict = finish_chrome_upload_result(
                result_dict, upload_name=upload_file.name, local_path=local_upload_path
            )
        elif name == "take_screenshot":
            fallback_path: Path | None = None
            if (
                requested_shot_path is None
                and reply.artifact_file is not None
                and self._home is not None
            ):
                fallback_path = _unique_shot_path(
                    _persistent_screenshots_dir(self._home),
                    "screenshot",
                    ".png",
                    stamp=_shot_stamp(self.pages),
                )
            result_dict = await asyncio.to_thread(
                finish_chrome_screenshot_result,
                result_dict,
                reply.artifact_file,
                requested_path=requested_shot_path,
                remote_path=reply.artifact_remote_path,
                fallback_path=fallback_path,
            )
        return types.CallToolResult.model_validate(result_dict)

    # meiva:note
    # Forward one call under the serial lock, pinned to `current_page`.
    async def call_tool(
        self, name: str, args: dict[str, object], current_page: int | None
    ) -> tuple[types.CallToolResult, int | None]:
        target_host, clean_args = split_host_arg(args, local_host=self._local_host)
        if target_host is not None:
            return (
                await self._forward_remote(target_host, name, clean_args, agent_id=None),
                current_page,
            )
        await self._require_published_arguments(name, clean_args)
        if name == RENEW_PAGE_TOOL:
            return _renew_requires_agent_result(), current_page
        async with self._lock:
            return await self._affinity_call(name, clean_args, current_page)

    # meiva:note
    # Forward one call pinned to the agent's page (per-agent affinity).
    async def call_tool_for_agent(
        self, name: str, args: dict[str, object], agent_id: UUID
    ) -> types.CallToolResult:
        target_host, clean_args = split_host_arg(args, local_host=self._local_host)
        if target_host is not None:
            return await self._forward_remote(target_host, name, clean_args, agent_id=agent_id)
        await self._require_published_arguments(name, clean_args)
        if name == RENEW_PAGE_TOOL:
            return await renew_agent_page(self, agent_id, clean_args)
        async with self._lock:
            page = await page_lifecycle.restored_page(self, agent_id)
            return await self._remember_call(name, clean_args, page, agent_id)

    async def call_tool_from_peer(
        self,
        name: str,
        args: dict[str, object],
        agent_id: UUID | None,
        source_host: str,
        *,
        capture_target_path: str | None = None,
        capture_file_ext: str | None = None,
    ) -> types.CallToolResult:
        if "host" in args:
            raise ValueError("nested 'host' forwarding is forbidden on a remote call")
        logger.info(
            "[browser-mcp] remote call {} from {} (agent={})",
            name,
            source_host,
            agent_id,
        )
        effective_args = dict(args)
        if (
            name == "take_screenshot"
            and (capture_target_path is not None or capture_file_ext is not None)
            and self._home is not None
        ):
            dest = _resolve_peer_screenshot_dest(
                home=self._home,
                target_home=self._user_home_dir,
                capture_target_path=capture_target_path,
                capture_file_ext=capture_file_ext,
                stamp=_shot_stamp(self.pages),
            )
            effective_args["filePath"] = str(dest)
        if agent_id is not None:
            result = await self.call_tool_for_agent(name, effective_args, agent_id)
        else:
            result, _ = await self.call_tool(name, effective_args, None)
        if (
            name == "take_screenshot"
            and "filePath" not in effective_args
            and self._home is not None
        ):
            return _stage_auto_screenshot(result, home=self._home, stamp=_shot_stamp(self.pages))
        return result

    async def _remember_call(
        self, name: str, args: dict[str, object], page: int | None, agent_id: UUID
    ) -> types.CallToolResult:
        result, updated = await self._affinity_call(name, args, page, agent_id)
        self.pages.set_agent_page(agent_id, updated)
        if updated != page:
            await page_lifecycle.remember_selection(self, agent_id, updated, result)
        return result

    # meiva:note
    # Re-pin to this connection's page, dropping affinity if the page vanished.
    async def _repin(self, current_page: int | None) -> int | None:
        if current_page is None:
            return None
        repin = await self._call("select_page", {"pageId": current_page})
        if repin.is_error:
            logger.warning(
                f"[browser-mcp] re-pin to page {current_page} failed "
                f"({text_of(repin)!r}); dropping affinity"
            )
            return None
        return current_page

    # meiva:note
    # Forward a `new_page` and record its TTL under the target of the page it made
    # (found between a target snapshot before and after). A page for an agent opens in
    # the background and is filed into the agent's tab group. A call without an agent
    # is the user's own (a link clicked in the desktop app) and comes to the front.
    async def _new_page(
        self, args: dict[str, object], agent_id: UUID | None
    ) -> types.CallToolResult:
        if agent_id is None:
            return await self._call("new_page", args)
        before = await self.tab_groups.snapshot()
        result = await self._call("new_page", {**args, "background": True})
        if not result.is_error:
            target_id = await self.tab_groups.group_new_page(
                agent_id, before, on_grouped=self.pages.mark_grouped
            )
            self.pages.register_created_page(target_id, agent_id, selected_id(result))
        return result

    async def _bootstrap_page(
        self, name: str, args: dict[str, object], *, agent_id: UUID | None
    ) -> tuple[types.CallToolResult, int | None]:
        """No tab of our own to act on. navigate_page can bootstrap one; anything else fails
        fast instead of touching another client's tab."""
        if name == "navigate_page" and isinstance(args.get("url"), str):
            result = await self._new_page(args, agent_id)
            return result, (selected_id(result) or None)
        return no_page_result(), None

    async def _affinity_call(
        self,
        name: str,
        args: dict[str, object],
        current_page: int | None,
        agent_id: UUID | None = None,
    ) -> tuple[types.CallToolResult, int | None]:
        page_scoped = name not in _MANAGEMENT_TOOLS

        if page_scoped:
            current_page = await self._repin(current_page)
            if current_page is None:
                return await self._bootstrap_page(name, args, agent_id=agent_id)
            tool = (await self._tool_catalog()).get(name)
            if "pageId" not in args and tool is not None and bound_page_id_required(tool):
                args = {**args, "pageId": current_page}

        # meiva:note
        # A page created here gets its TTL slot (see `page_lifecycle`) and tab
        # group in `_new_page`; a listing that drifted off the parseable shape
        # registers nothing.
        if name == "new_page":
            result = await self._new_page(args, agent_id)
        else:
            result = await self._call(name, args)
        if name == "close_page" and not result.is_error:
            # meiva:note
            # A clean close drops the TTL slot with the page; the shared
            # `_page_id` normalization accepts an integral-float pageId too
            # (bool is rejected so a JSON `true` can never alias page id 1).
            self.pages.drop_page_ttl(_page_id(args.get("pageId")))
        return result, self._next_page(name, args, result, current_page)

    @staticmethod
    def _next_page(
        name: str, args: dict[str, object], result: types.CallToolResult, current_page: int | None
    ) -> int | None:
        """The connection's current page after this call resolved."""
        if result.is_error:
            return current_page
        if name == "new_page":
            return selected_id(result) or current_page  # the freshly opened tab
        if name == "select_page":
            pid = _page_id(args.get("pageId"))
            return pid if pid is not None else current_page
        if name == "close_page" and args.get("pageId") == current_page:
            return None
        # meiva:note
        # navigate_page (forwarded) and every other page-scoped op stay re-pinned.
        return current_page


_ConnPage = int | None  # the connection's current page


async def handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    daemon_ref: list[ChromeMcpDaemon | None],
    clients: set[asyncio.Task[None]] | None = None,
) -> None:
    """One agent bridge connection. Requests carrying an `agent_id` resolve
    their page from the per-agent registry (a fresh connection — exec
    subprocess child — inherits the agent's page); the rest track their own
    page (``call_tool``). `daemon_ref` is a
    mutable cell so the handler always sees the current daemon across
    connects; when None (starting), it returns a pre-execution error."""
    task = asyncio.current_task()
    if clients is not None and task is not None:
        clients.add(task)
    conn_page: _ConnPage = None
    try:
        with suppress(ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            while line := await reader.readline():
                conn_page = await serve_line(line, writer, daemon_ref[0], conn_page)
    finally:
        if clients is not None and task is not None:
            clients.discard(task)
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def socket_in_use(path: Path) -> bool:
    """True when a live process is already listening on ``path``.

    A successful connect proves an occupant; ``FileNotFoundError`` /
    ``ConnectionRefusedError`` mean a stale socket (nobody listening) and are
    safe to unlink. Any other error is treated as occupied — fail closed
    rather than risk stealing a live instance's socket.
    """
    try:
        reader, writer = await asyncio.open_unix_connection(path=path)
    except (FileNotFoundError, ConnectionRefusedError):
        return False
    except OSError:
        return True
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    del reader  # nothing to close on a StreamReader; the writer close suffices
    return True


async def _open_daemon_socket(
    home: Path,
    browser_cdp_port: int,
    daemon_ref: list[ChromeMcpDaemon | None],
    clients: set[asyncio.Task[None]],
    socket_path: Path | None = None,
) -> tuple[Path, asyncio.Server]:
    browser_url = f"http://127.0.0.1:{browser_cdp_port}"
    sock = socket_path if socket_path is not None else chrome_mcp_socket(home, browser_cdp_port)
    ensure_mcp_socket_parent(sock)
    # meiva:note
    # Single-instance guard: probe before unlinking so a live daemon's socket is never stolen.
    if await socket_in_use(sock):
        logger.error(
            "[browser-mcp] socket {} is already served by a live daemon — "
            "refusing to start a second instance",
            sock,
        )
        raise SystemExit(1)
    with suppress(OSError):
        sock.unlink()

    server = await asyncio.start_unix_server(
        lambda r, w: handle_client(r, w, daemon_ref, clients), path=str(sock), limit=_LINE_LIMIT
    )
    logger.info(f"[browser-mcp] listening on {sock} (upstream {browser_url})")
    return sock, server


async def _shutdown_daemon(
    *,
    tab_groups: AgentTabGroups,
    current_stack: AsyncExitStack | None,
    server: asyncio.Server,
    clients: set[asyncio.Task[None]],
    sock: Path,
) -> None:
    logger.info("[browser-mcp] shutting down")
    tab_groups.cancel_pending()
    # meiva:note
    # Two bounded steps, so the daemon may keep closing for up to
    # the companion lifecycle plan's grace period, which the launchd unit's
    # `ExitTimeOut` bounds.
    await bounded_stack_close(current_stack, "upstream stack close during shutdown")
    server.close()
    for client in tuple(clients):
        client.cancel()
    await bounded(server.wait_closed(), "server close")
    with suppress(OSError):
        sock.unlink()


async def serve_daemon_loop(
    *,
    home: Path,
    browser_cdp_port: int,
    stop: asyncio.Event,
    clock: Clock,
    default_ttl_seconds: float,
    open_upstream: Callable[[], Awaitable[tuple[ClientSession, AsyncExitStack | None]]],
    socket_path: Path | None = None,
    user_home_dir: Path | None = None,
    local_host: str | None = None,
    forwarder: DesktopPeerForwarder | None = None,
) -> None:
    daemon_ref: list[ChromeMcpDaemon | None] = [None]
    clients: set[asyncio.Task[None]] = set()
    sock, server = await _open_daemon_socket(
        home, browser_cdp_port, daemon_ref, clients, socket_path
    )
    pages = PageRegistry(
        default_ttl_seconds=default_ttl_seconds,
        clock=clock,
        store=FileRecordStore(page_ledger_path(home)),
        selection_store=FileSelectionStore(selection_path(home)),
    )
    async with asyncio.TaskGroup() as tasks:
        extension_worker = ExtensionWorker(
            browser_cdp_port,
            timers=clock,
            extension_dir=staged_extension_dir(home),
        )
        tab_groups = AgentTabGroups(browser_cdp_port, tasks, worker=extension_worker)
        current_stack: AsyncExitStack | None = None
        try:
            try:
                session, current_stack = await open_upstream()
            except StoppingError:
                report_daemon_exit(DeathReason.STOPPED)
                return
            guard = UpstreamGuard(session, clock.timers)
            daemon = ChromeMcpDaemon(
                session,
                pages,
                tab_groups,
                guard,
                home=home,
                user_home_dir=user_home_dir,
                local_host=local_host,
                forwarder=forwarder,
            )
            daemon_ref[0] = daemon
            await _serve_generation(daemon, stop, cdp_port=browser_cdp_port, timers=clock)
            report_daemon_exit(guard.reason or DeathReason.STOPPED)
            if daemon.dead.is_set():
                raise RuntimeError("browser-mcp upstream died; explicit service restart required")
        finally:
            await _shutdown_daemon(
                tab_groups=tab_groups,
                current_stack=current_stack,
                server=server,
                clients=clients,
                sock=sock,
            )


# meiva:note
# Start the browser-mcp daemon of `home`.
async def run(
    *,
    home: Path,
    browser_cdp_port: int,
    connect_timeout_reader: Callable[[], float],
    clock: Clock,
    default_ttl_seconds: float = page_lifecycle.DEFAULT_PAGE_TTL_SECONDS,
    socket_path: Path | None = None,
    user_home_dir: Path | None = None,
    local_host: str | None = None,
    forwarder: DesktopPeerForwarder | None = None,
) -> None:
    browser_url = f"http://127.0.0.1:{browser_cdp_port}"
    async with shutdown_event() as stop:
        await serve_daemon_loop(
            home=home,
            browser_cdp_port=browser_cdp_port,
            stop=stop,
            clock=clock,
            default_ttl_seconds=default_ttl_seconds,
            open_upstream=lambda: create_upstream(
                browser_url,
                stop,
                connect_timeout_reader=connect_timeout_reader,
                explicit_pages=True,
            ),
            socket_path=socket_path,
            user_home_dir=user_home_dir,
            local_host=local_host,
            forwarder=forwarder,
        )


# meiva:note
# Serve one upstream connection until it dies or the stop event fires. The
# upstream watchdog and the expired-page reaper run per connection, so they live
# in a group that closes with it.
async def _serve_generation(
    daemon: ChromeMcpDaemon,
    stop: asyncio.Event,
    *,
    cdp_port: int,
    timers: Timers,
) -> None:
    async with asyncio.TaskGroup() as helpers:
        watchdog = helpers.create_task(
            contained(
                upstream_watchdog(daemon.guard, stop),
                "upstream watchdog",
            )
        )
        reaper = helpers.create_task(
            contained(expired_page_reaper(daemon, stop), "expired-page reaper")
        )
        # Repair duplicate agent tab groups on connection.
        converge = helpers.create_task(
            contained(daemon.tab_groups.converge_all(), "tab group convergence")
        )
        # Keep new tab groups unpinned.
        unpin = helpers.create_task(
            contained(
                stop_pinning_new_tab_groups(cdp_port, timers=timers), "tab group auto-pin setting"
            )
        )
        try:
            await await_death_or_stop(daemon.dead, stop)
        finally:
            watchdog.cancel()
            reaper.cancel()
            converge.cancel()
            unpin.cancel()


# meiva:note
# Process-entry wiring assembled from the launch flags, the launch environment and the captured
# LoadedCommit.
@dataclass(frozen=True)
class BrowserMcpEntryWiring:
    process_name: str
    image: LoadedCommit
    process_home: Path
    host_home: Path
    host_identity: MachineFacts
    browser_cdp_port: int
    clock: Clock
    launch: SidecarLaunch

    @property
    def peer_socket(self) -> Path:
        return desktop_peer_socket(self.host_home)


# meiva:note
# Assemble the process-entry collaborators from what the launcher named (`launch`), the
# environment the entry booted with (its clock) and the captured LoadedCommit, so
# `main()` wires telemetry and daemon runtime parameters from values read once.
def build_entry_wiring(
    *,
    env: dict[str, str],
    image: LoadedCommit,
    homes: ProcessHomes,
    launch: SidecarLaunch,
    cdp_port: int = FIXED_PORTS["browser"],
) -> BrowserMcpEntryWiring:
    return BrowserMcpEntryWiring(
        process_name="browser-mcp",
        image=image,
        process_home=homes.meiva_home.resolve(),
        host_home=homes.host_home,
        host_identity=MachineFacts.of(name=launch.name),
        browser_cdp_port=cdp_port,
        clock=system_clock(env),
        launch=launch,
    )


@dataclass(frozen=True)
class BrowserMcpArgs:
    home: Path | None = None
    cdp_port: int = FIXED_PORTS["browser"]
    chrome_profile: Path | None = None
    socket: Path | None = None
    machine_name: str = ""


def parse_args(argv: Sequence[str] | None = None) -> BrowserMcpArgs:
    parser = argparse.ArgumentParser(description="Shared Chrome MCP daemon")
    _ = parser.add_argument("--meiva-home", dest="home", type=Path, default=None)
    _ = parser.add_argument("--cdp-port", type=int, default=FIXED_PORTS["browser"])
    _ = parser.add_argument("--chrome-profile", type=Path, default=None)
    _ = parser.add_argument(
        "--socket", type=Path, default=None, help="Listen on this Unix socket path"
    )
    add_launch_arguments(parser)
    ns = vars(parser.parse_args(argv))
    return BrowserMcpArgs(
        home=ns["home"] if isinstance(ns["home"], Path) else None,
        cdp_port=ns["cdp_port"] if isinstance(ns["cdp_port"], int) else FIXED_PORTS["browser"],
        chrome_profile=ns["chrome_profile"] if isinstance(ns["chrome_profile"], Path) else None,
        socket=ns["socket"] if isinstance(ns["socket"], Path) else None,
        machine_name=ns["machine_name"] if isinstance(ns["machine_name"], str) else "",
    )


def _safe_machine_name(host_identity: MachineFacts) -> str:
    try:
        return host_identity.name()
    except MachineNameMissing:
        return "local"


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    image = LoadedCommit.capture()
    homes = ProcessHomes.from_environment(os.environ, user_home=user_home())
    home = (homes.meiva_home if args.home is None else args.home.expanduser()).resolve()
    homes = replace(homes, meiva_home=home)
    env = process_environment(ProcessKind.BROWSER_COMPANION, environ=os.environ, homes=homes)
    launch = resolve_launch(name=args.machine_name)
    wiring = build_entry_wiring(
        env=env, image=image, homes=homes, launch=launch, cdp_port=args.cdp_port
    )
    init_gateway_process(
        name=wiring.process_name,
        machine_reader=lambda: _safe_machine_name(wiring.host_identity),
        image=wiring.image,
        home=wiring.process_home,
    )
    asyncio.run(
        run(
            home=wiring.process_home,
            browser_cdp_port=wiring.browser_cdp_port,
            connect_timeout_reader=lambda: CONNECT_TIMEOUT_S,
            clock=wiring.clock,
            socket_path=args.socket,
            user_home_dir=user_home(),
            local_host=wiring.launch.name,
            forwarder=UnixDesktopPeerForwarder(wiring.peer_socket),
        )
    )


if __name__ == "__main__":
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()
