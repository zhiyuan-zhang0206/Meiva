"""Two-host end-to-end integration tests for cross-host Chrome & Computer Use MCP forwarding.

Connects Host A and Host B through real `desktop-peer.sock` Unix listeners, real `:18282`-style
authenticated HTTP peer listeners (`serve_peer_listener`), real `AgentMessagePeerExchange`, real
`browser.mcp_daemon.serve_daemon_loop`, and real `ComputerMcpDaemon` Unix socket servers.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import tempfile
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx
import pytest
from mcp import ClientSession, types

from base.api_contracts.host.desktop_mcp import DESKTOP_MCP_MAX_TRANSFER_BYTES, encode_file_payload
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.native_process.loaded_commit import LoadedCommit
from base.paths import chrome_mcp_socket, computer_mcp_socket, desktop_peer_socket
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.agent_host.invocation.host_runtime.config import digest_local_token
from meiva_meta_harness.desktop.browser.mcp_daemon import serve_daemon_loop
from meiva_meta_harness.desktop.computer.config import COMPUTER_USE_CONFIG
from meiva_meta_harness.desktop.computer.execute import TOOLS as COMPUTER_TOOLS
from meiva_meta_harness.desktop.computer.mcp_daemon import ComputerMcpDaemon
from meiva_meta_harness.desktop.computer.tests.slices import AuditLog, FakeDesktopHelper
from meiva_meta_harness.desktop.computer.tests.slices import audit_log as audit_log
from meiva_meta_harness.desktop.peer_forward import (
    UnixDesktopPeerForwarder,
    finish_chrome_screenshot_result,
    map_capture_target_path,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.config import PeerConfig
from meiva_meta_harness.fleet.desktop_mcp import DesktopMcpPeer, serve_desktop_peer
from meiva_meta_harness.fleet.listener import serve_peer_listener
from meiva_meta_harness.host.permissions_helper.wire import (
    ClickResult,
    FrontmostApp,
    IndicatorStopResult,
    ScreencaptureResult,
    ScreenSize,
)

_BEARER = secrets.token_hex(16)
_IMAGE = LoadedCommit(source_root=Path(), sha="b" * 40)
_AGENT = agent_uuid(501)
_PNG_HEADER = (
    b"\x89PNG\r\n\x1a\n"
    + b"\x00\x00\x00\x0dIHDR"
    + (400).to_bytes(4, "big")
    + (200).to_bytes(4, "big")
    + b"\x08\x06\x00\x00\x00"
    + b"FAKE_PNG_BODY"
)


class _RecordingHelper(FakeDesktopHelper):
    def __init__(self, label: str, *, png_bytes: bytes = _PNG_HEADER) -> None:
        self.label = label
        self.png_bytes = png_bytes
        self.calls: list[tuple[str, dict[str, object]]] = []

    def screen_size(self) -> ScreenSize:
        return {"x": 0.0, "y": 0.0, "w": 200.0, "h": 100.0, "scale": 2.0}

    def frontmost_app(self) -> FrontmostApp:
        return {"app": self.label}

    def screencapture_region(
        self, x: int, y: int, w: int, h: int, path: str
    ) -> ScreencaptureResult:
        self.calls.append(("screencapture_region", {"x": x, "y": y, "w": w, "h": h, "path": path}))
        _ = Path(path).write_bytes(self.png_bytes)
        return {"path": path, "bytes": len(self.png_bytes)}

    def click(
        self,
        x: float,
        y: float,
        *,
        double: bool = False,
        button: str = "left",
        click_count: int | None = None,
        modifiers: list[str] | None = None,
        duration_ms: float | None = None,
    ) -> ClickResult:
        del button, click_count, modifiers, duration_ms
        self.calls.append(("click", {"x": x, "y": y, "double": double}))
        return {"clicked": {"x": x, "y": y}, "double": double}

    def indicator_stop(self) -> IndicatorStopResult:
        return {"stopped": True}


class _RecordingChromeUpstream:
    def __init__(self, label: str) -> None:
        self.label = label
        self.next_id = 1
        self.pages: dict[int, str] = {}
        self.selected: int | None = None
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.uploaded_seen: list[tuple[Path, bytes]] = []
        self.saved_shot_paths: list[Path] = []
        self.auto_temp_shot_paths: list[Path] = []
        self.auto_temp_bytes: bytes | None = None
        self.upload_should_fail = False

    async def send_ping(self) -> types.EmptyResult:
        return types.EmptyResult()

    async def list_tools(self) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="list_pages", description="List pages", input_schema={"properties": {}}
                ),
                types.Tool(
                    name="new_page",
                    description="Open page",
                    input_schema={"properties": {"url": {"type": "string"}}, "required": ["url"]},
                ),
                types.Tool(
                    name="upload_file",
                    description="Upload file",
                    input_schema={
                        "properties": {
                            "pageId": {"type": "number"},
                            "uid": {"type": "string"},
                            "filePath": {"type": "string"},
                        },
                        "required": ["pageId", "uid", "filePath"],
                    },
                ),
                types.Tool(
                    name="take_screenshot",
                    description="Take screenshot",
                    input_schema={
                        "properties": {
                            "pageId": {"type": "number"},
                            "filePath": {"type": "string"},
                            "format": {"type": "string"},
                        },
                        "required": ["pageId"],
                    },
                ),
            ]
        )

    def _listing(self) -> types.CallToolResult:
        lines = [
            f"  {pid}: {self.label} ({url}){' [selected]' if pid == self.selected else ''}"
            for pid, url in self.pages.items()
        ]
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="\n".join(lines))],
            is_error=False,
        )

    async def call_tool(self, name: str, args: dict[str, object]) -> types.CallToolResult:
        self.calls.append((name, dict(args)))
        if name == "new_page":
            pid = self.next_id
            self.next_id += 1
            self.pages[pid] = str(args.get("url", "about:blank"))
            self.selected = pid
            return self._listing()
        if name == "select_page":
            self.selected = int(str(args["pageId"]))
            return self._listing()
        if name == "list_pages":
            return self._listing()
        if name == "upload_file":
            return self._handle_upload(Path(str(args["filePath"])))
        if name == "take_screenshot":
            return self._handle_screenshot(args.get("filePath"))
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"ran {name}")],
            is_error=False,
        )

    def _handle_upload(self, fp: Path) -> types.CallToolResult:
        self.uploaded_seen.append((fp, fp.read_bytes()))
        if self.upload_should_fail:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"upload rejected for {fp}")],
                is_error=True,
            )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"File uploaded from {fp}.")],
            is_error=False,
        )

    def _handle_screenshot(self, raw_fp: object) -> types.CallToolResult:
        if isinstance(raw_fp, str):
            dest = Path(raw_fp)
            dest.parent.mkdir(parents=True, exist_ok=True)
            _ = dest.write_bytes(_PNG_HEADER)
            self.saved_shot_paths.append(dest)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Saved screenshot to {dest}.")],
                is_error=False,
            )
        if self.auto_temp_bytes is not None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="chrome-devtools-mcp-"))
            dest = tmp_dir / "screenshot.png"
            _ = dest.write_bytes(self.auto_temp_bytes)
            self.auto_temp_shot_paths.append(dest)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Saved screenshot to {dest}.")],
                is_error=False,
            )
        return types.CallToolResult(
            content=[types.ImageContent(type="image", data="aGVsbG8=", mime_type="image/png")],
            is_error=False,
        )


@dataclass(frozen=True)
class _Cluster:
    root: Path
    home_a: Path
    home_b: Path
    user_home_a: Path
    user_home_b: Path
    peer_sock_a: Path
    chrome_sock_a: Path
    chrome_sock_b: Path
    comp_sock_a: Path
    comp_sock_b: Path
    helper_a: _RecordingHelper
    helper_b: _RecordingHelper
    up_a: _RecordingChromeUpstream
    up_b: _RecordingChromeUpstream
    comp_a: ComputerMcpDaemon
    comp_b: ComputerMcpDaemon

    async def computer(
        self, tool: str, args: dict[str, object], *, on_b: bool = False, other: bool = False
    ) -> dict[str, object]:
        return await _socket_roundtrip(
            self.comp_sock_b if on_b else self.comp_sock_a,
            {
                "id": 8,
                "method": "call_tool",
                "tool": tool,
                "args": args,
                "agent_id": str(agent_uuid(502) if other else _AGENT),
            },
        )


async def _socket_roundtrip(sock_path: Path, payload: dict[str, object]) -> dict[str, object]:
    reader, writer = await asyncio.open_unix_connection(path=str(sock_path), limit=64 * 1024 * 1024)
    try:
        writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await writer.drain()
        line = await reader.readline()
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
    parsed = object_of(json.loads, line)
    assert is_object_dict(parsed)
    return parsed


def _first_text(resp: dict[str, object]) -> str:
    result = resp["result"]
    assert is_object_dict(result)
    content = result["content"]
    assert is_object_list(content) and is_object_dict(content[0])
    return str(content[0]["text"])


async def _wait_chrome_ready(sock_path: Path) -> None:
    async with asyncio.timeout(5.0):
        while True:
            try:
                reply = await _socket_roundtrip(sock_path, {"id": 0, "method": "status"})
            except OSError:
                await asyncio.sleep(0.02)
                continue
            if reply.get("ok") is True and reply.get("result") is True:
                return
            await asyncio.sleep(0.02)


@asynccontextmanager
async def _serve_desktop_pair(
    home: Path,
    user_home_dir: Path,
    local_host: str,
    peer_sock: Path,
    upstream: _RecordingChromeUpstream,
    computer_daemon: ComputerMcpDaemon,
    cdp_port: int,
) -> AsyncGenerator[tuple[Path, Path]]:
    chrome_sock = chrome_mcp_socket(home, cdp_port)
    comp_sock = computer_mcp_socket(home)
    chrome_sock.parent.mkdir(parents=True, exist_ok=True)
    stop = asyncio.Event()

    async def open_upstream() -> tuple[ClientSession, AsyncExitStack | None]:
        return cast("ClientSession", upstream), None

    chrome_task = asyncio.create_task(
        serve_daemon_loop(
            home=home,
            browser_cdp_port=cdp_port,
            stop=stop,
            clock=system_clock(),
            default_ttl_seconds=86400.0,
            open_upstream=open_upstream,
            socket_path=chrome_sock,
            user_home_dir=user_home_dir,
            local_host=local_host,
            forwarder=UnixDesktopPeerForwarder(peer_sock),
        )
    )
    comp_srv = await asyncio.start_unix_server(
        computer_daemon.handle,
        path=str(comp_sock),
        limit=64 * 1024 * 1024,
    )
    try:
        await _wait_chrome_ready(chrome_sock)
        yield chrome_sock, comp_sock
    finally:
        stop.set()
        comp_srv.close()
        _ = await asyncio.gather(chrome_task, comp_srv.wait_closed())
        comp_sock.unlink(missing_ok=True)


@asynccontextmanager
async def _two_host_cluster(
    port_a: int, port_b: int, cdp_a: int, cdp_b: int
) -> AsyncGenerator[_Cluster]:
    with tempfile.TemporaryDirectory(prefix="t2h-", dir="/tmp") as tmp:
        root = Path(tmp)
        home_a, home_b = root / "a", root / "b"
        user_home_a, user_home_b = root / "users" / "alice", root / "users" / "bob"
        for d in (home_a, home_b, user_home_a, user_home_b):
            d.mkdir(parents=True)
        peer_sock_a, peer_sock_b = desktop_peer_socket(home_a), desktop_peer_socket(home_b)
        helper_a, helper_b = _RecordingHelper("LocalA"), _RecordingHelper("RemoteB")
        up_a, up_b = _RecordingChromeUpstream("ChromeA"), _RecordingChromeUpstream("ChromeB")
        comp_a = ComputerMcpDaemon(
            COMPUTER_USE_CONFIG,
            str(computer_mcp_socket(home_a)),
            helper=helper_a,
            clock=system_clock(),
            home=home_a,
            swiftc=None,
            local_host="host-a",
            forwarder=UnixDesktopPeerForwarder(peer_sock_a),
        )
        comp_b = ComputerMcpDaemon(
            COMPUTER_USE_CONFIG,
            str(computer_mcp_socket(home_b)),
            helper=helper_b,
            clock=system_clock(),
            home=home_b,
            swiftc=None,
            local_host="host-b",
            forwarder=UnixDesktopPeerForwarder(peer_sock_b),
        )
        async with (
            _serve_desktop_pair(
                home_a, user_home_a, "host-a", peer_sock_a, up_a, comp_a, cdp_a
            ) as (
                chrome_sock_a,
                comp_sock_a,
            ),
            _serve_desktop_pair(
                home_b, user_home_b, "host-b", peer_sock_b, up_b, comp_b, cdp_b
            ) as (
                chrome_sock_b,
                comp_sock_b,
            ),
        ):
            endpoints = {
                "host-a": httpx.URL(f"http://127.0.0.1:{port_a}"),
                "host-b": httpx.URL(f"http://127.0.0.1:{port_b}"),
            }
            peer_a = DesktopMcpPeer(
                local_host="host-a",
                known_hosts=frozenset({"host-a", "host-b"}),
                peer_hosts=frozenset({"host-b"}),
                exchange=AgentMessagePeerExchange(endpoints.__getitem__, bearer_token=_BEARER),
                home=home_a,
                user_home_dir=user_home_a,
                chrome_socket=chrome_sock_a,
                computer_socket=comp_sock_a,
                caller_lookup=lambda _uid: ("Coordinator", 18),
            )
            peer_b = DesktopMcpPeer(
                local_host="host-b",
                known_hosts=frozenset({"host-a", "host-b"}),
                peer_hosts=frozenset({"host-a"}),
                exchange=AgentMessagePeerExchange(endpoints.__getitem__, bearer_token=_BEARER),
                home=home_b,
                user_home_dir=user_home_b,
                chrome_socket=chrome_sock_b,
                computer_socket=comp_sock_b,
            )
            stop = asyncio.Event()
            ready = [asyncio.Event() for _ in range(4)]
            digest = digest_local_token(_BEARER)
            tasks = [
                asyncio.create_task(
                    serve_peer_listener(
                        PeerConfig(port=port_a, endpoints={"host-b": str(endpoints["host-b"])}),
                        home_a,
                        _IMAGE,
                        stop,
                        ready[0].set,
                        (peer_a.route(),),
                        cluster_token_digest=digest,
                    )
                ),
                asyncio.create_task(
                    serve_peer_listener(
                        PeerConfig(port=port_b, endpoints={"host-a": str(endpoints["host-a"])}),
                        home_b,
                        _IMAGE,
                        stop,
                        ready[1].set,
                        (peer_b.route(),),
                        cluster_token_digest=digest,
                    )
                ),
                asyncio.create_task(
                    serve_desktop_peer(peer_sock_a, peer_a, stop, ready[2].set, euid=os.geteuid())
                ),
                asyncio.create_task(
                    serve_desktop_peer(peer_sock_b, peer_b, stop, ready[3].set, euid=os.geteuid())
                ),
            ]
            for ev in ready:
                await asyncio.wait_for(ev.wait(), timeout=5.0)
            try:
                yield _Cluster(
                    root=root,
                    home_a=home_a,
                    home_b=home_b,
                    user_home_a=user_home_a,
                    user_home_b=user_home_b,
                    peer_sock_a=peer_sock_a,
                    chrome_sock_a=chrome_sock_a,
                    chrome_sock_b=chrome_sock_b,
                    comp_sock_a=comp_sock_a,
                    comp_sock_b=comp_sock_b,
                    helper_a=helper_a,
                    helper_b=helper_b,
                    up_a=up_a,
                    up_b=up_b,
                    comp_a=comp_a,
                    comp_b=comp_b,
                )
            finally:
                stop.set()
                _ = await asyncio.gather(*tasks)


async def _verify_local_and_headless_computer(c: _Cluster) -> None:
    local_resp = await _socket_roundtrip(
        c.comp_sock_a,
        {
            "id": 1,
            "method": "call_tool",
            "tool": "click",
            "args": {"x": 20, "y": 40, "host": "host-a"},
            "agent_id": str(_AGENT),
        },
    )
    assert local_resp["ok"] is True
    assert len(c.helper_a.calls) == 1 and c.helper_b.calls == []
    c.helper_a.calls.clear()
    _ = await _socket_roundtrip(
        c.comp_sock_a,
        {
            "id": 2,
            "method": "call_tool",
            "tool": "release_control",
            "args": {},
            "agent_id": str(_AGENT),
        },
    )
    headless_comp = ComputerMcpDaemon(
        COMPUTER_USE_CONFIG,
        "/nonexistent-headless.sock",
        helper=None,
        clock=system_clock(),
        home=c.home_a,
        swiftc=None,
        local_host="host-a",
        forwarder=UnixDesktopPeerForwarder(c.peer_sock_a),
    )
    headless_snap = await headless_comp._dispatch(
        {
            "id": 99,
            "method": "call_tool",
            "tool": "snapshot",
            "args": {"host": "host-b"},
            "agent_id": str(_AGENT),
        }
    )
    assert headless_snap["ok"] is True


async def _verify_remote_computer_dual_save(c: _Cluster, audit_log: AuditLog) -> None:
    snap_resp = await _socket_roundtrip(
        c.comp_sock_a,
        {
            "id": 3,
            "method": "call_tool",
            "tool": "snapshot",
            "args": {"host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert snap_resp["ok"] is True, snap_resp
    assert c.helper_a.calls == [] and c.comp_a._state.screen.holder is None
    assert c.comp_b._state.screen.holder is None
    payload = object_of(json.loads, _first_text(snap_resp))
    assert is_object_dict(payload)
    local_snap, remote_snap = Path(str(payload["path"])), Path(str(payload["remote_path"]))
    assert local_snap.resolve().is_relative_to(c.home_a.resolve())
    assert remote_snap.resolve().is_relative_to(c.home_b.resolve())
    assert local_snap.name == remote_snap.name
    assert local_snap.read_bytes() == _PNG_HEADER and remote_snap.read_bytes() == _PNG_HEADER
    await _verify_remote_computer_click_and_release(c, audit_log)


async def _verify_remote_computer_click_and_release(c: _Cluster, audit_log: AuditLog) -> None:
    click_resp = await _socket_roundtrip(
        c.comp_sock_a,
        {
            "id": 4,
            "method": "call_tool",
            "tool": "click",
            "args": {"x": 40, "y": 60, "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert click_resp["ok"] is True
    assert ("click", {"x": 20.0, "y": 30.0, "double": False}) in c.helper_b.calls
    rel_resp = await _socket_roundtrip(
        c.comp_sock_a,
        {
            "id": 5,
            "method": "call_tool",
            "tool": "release_control",
            "args": {"host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert rel_resp["ok"] is True and c.comp_b._state.screen.holder is None
    remote_audits = [
        ev
        for ev in audit_log
        if ev["event_type"] == "computer_action" and ev["payload"].get("source_host") == "host-a"
    ]
    assert len(remote_audits) >= 3


async def test_control_stays_on_one_host_until_release_or_confirmed_kick(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    async with _two_host_cluster(*(unused_tcp_port_factory() for _ in range(4))) as c:
        lookup = UnixDesktopPeerForwarder(c.peer_sock_a)
        assert await lookup.lookup_caller(_AGENT) == (18, "Coordinator")
        missing = UnixDesktopPeerForwarder(c.root / "missing.sock")
        assert await missing.lookup_caller(_AGENT) == (None, None)
        local: dict[str, object] = {"x": 10, "y": 15}
        remote = {**local, "host": "host-b"}
        assert (await c.computer("click", local))["ok"]
        conflict = await c.computer("click", local, other=True)
        assert not conflict["ok"] and f"#18 (Coordinator, {_AGENT})" in str(conflict["error"])
        blocked = await c.computer("click", remote)
        assert not blocked["ok"] and 'release_control(host="host-a")' in str(blocked["error"])
        assert not c.helper_b.calls
        assert (await c.computer("snapshot", {"host": "host-b"}))["ok"]
        assert c.comp_b._state.screen.holder is None
        assert not (await c.computer("click", remote))["ok"]
        assert (await c.computer("release_control", {}))["ok"]


async def test_stale_remote_control_clears_after_confirming_a_user_kick(
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    async with _two_host_cluster(*(unused_tcp_port_factory() for _ in range(4))) as c:
        local: dict[str, object] = {"x": 10, "y": 15}
        remote = {**local, "host": "host-b"}
        assert (await c.computer("click", remote))["ok"]
        assert c.comp_b._state.screen.holder == _AGENT
        assert not c.comp_b._agent_hosts
        conflict = await c.computer("click", local, on_b=True, other=True)
        assert not conflict["ok"] and f"#18 (Coordinator, {_AGENT}, from host-a)" in str(
            conflict["error"]
        )
        assert (await c.computer("cursor_position", {}))["ok"]
        assert not (await c.computer("release_control", {}))["ok"]
        blocked = await c.computer("click", local)
        assert not blocked["ok"] and 'release_control(host="host-b")' in str(blocked["error"])
        assert not c.helper_a.calls
        assert (await c.computer("release_control", {"force": True}, on_b=True, other=True))["ok"]
        stale = await c.computer("release_control", {"host": "host-b"})
        assert not stale["ok"] and "not the holder" in str(stale["error"])
        assert (await c.computer("click", local))["ok"]


async def _verify_chrome_pages_and_uploads(c: _Cluster) -> None:
    new_page_resp = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 6,
            "method": "call_tool",
            "tool": "new_page",
            "args": {"url": "https://example.test/", "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert new_page_resp["ok"] is True and c.up_a.calls == [] and c.up_b.selected == 1
    list_resp = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 7,
            "method": "call_tool",
            "tool": "list_pages",
            "args": {"host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert list_resp["ok"] is True and "ChromeB" in _first_text(list_resp)

    upload_src = c.root / "sample.txt"
    _ = upload_src.write_bytes(b"hello cross-machine upload")
    upload_resp = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 8,
            "method": "call_tool",
            "tool": "upload_file",
            "args": {"uid": "el-1", "filePath": str(upload_src), "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert upload_resp["ok"] is True
    assert is_object_dict(upload_resp["result"]) and upload_resp["result"]["isError"] is False
    staged_path, seen_bytes = c.up_b.uploaded_seen[-1]
    assert seen_bytes == b"hello cross-machine upload"
    assert not staged_path.exists() and not staged_path.parent.exists()
    assert str(upload_src) in _first_text(upload_resp)
    assert str(staged_path) not in _first_text(upload_resp)

    c.up_b.upload_should_fail = True
    failed_upload = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 9,
            "method": "call_tool",
            "tool": "upload_file",
            "args": {"uid": "el-1", "filePath": str(upload_src), "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    failed_staged, _ = c.up_b.uploaded_seen[-1]
    assert failed_upload["ok"] is True and not failed_staged.exists()
    assert str(failed_staged) not in _first_text(failed_upload)
    c.up_b.upload_should_fail = False

    huge_upload = c.root / "huge.bin"
    _ = huge_upload.write_bytes(b"z" * (DESKTOP_MCP_MAX_TRANSFER_BYTES + 1))
    calls_before = len(c.up_b.calls)
    oversized_resp = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 10,
            "method": "call_tool",
            "tool": "upload_file",
            "args": {"uid": "el-1", "filePath": str(huge_upload), "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert oversized_resp["ok"] is False and "transfer limit" in str(oversized_resp["error"])
    assert len(c.up_b.calls) == calls_before


async def _verify_chrome_dual_screenshots(c: _Cluster) -> None:
    inline_shot = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 11,
            "method": "call_tool",
            "tool": "take_screenshot",
            "args": {"host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert inline_shot["ok"] is True and "image" in json.dumps(inline_shot["result"])
    assert not (c.home_a / "logs" / "browser" / "screenshots").exists()
    assert not (c.home_b / "logs" / "browser" / "screenshots").exists()

    # Shared absolute path (/tmp/...): saved persistently on the target and written locally.
    shared_dest = c.root / "shared" / "shot.png"
    file_shot = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 12,
            "method": "call_tool",
            "tool": "take_screenshot",
            "args": {"filePath": str(shared_dest), "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert file_shot["ok"] is True, file_shot
    assert shared_dest.read_bytes() == _PNG_HEADER
    assert c.up_b.saved_shot_paths[-1].resolve() == shared_dest.resolve()
    assert str(shared_dest) in _first_text(file_shot)

    # $HOME prefix mapping across different usernames (alice -> bob): both copies persist.
    alice_shot = c.user_home_a / "shots" / "page.png"
    bob_shot = c.user_home_b / "shots" / "page.png"
    home_shot = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 13,
            "method": "call_tool",
            "tool": "take_screenshot",
            "args": {"filePath": str(alice_shot), "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert home_shot["ok"] is True, home_shot
    assert alice_shot.read_bytes() == _PNG_HEADER and bob_shot.read_bytes() == _PNG_HEADER
    assert str(alice_shot) in _first_text(home_shot)
    assert str(bob_shot.resolve()) in _first_text(home_shot)
    await _verify_chrome_screenshot_fallbacks(c)


async def _verify_chrome_screenshot_fallbacks(c: _Cluster) -> None:
    # Unwritable target on Host B (alice's path is writable, bob's path is a directory):
    # Host B falls back to <home_b>/logs/browser/screenshots/ and keeps it; Host A still saves.
    alice_fb = c.user_home_a / "fb" / "shot.png"
    (c.user_home_b / "fb" / "shot.png").mkdir(parents=True)
    fb_shot = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 14,
            "method": "call_tool",
            "tool": "take_screenshot",
            "args": {"filePath": str(alice_fb), "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert fb_shot["ok"] is True, fb_shot
    assert alice_fb.read_bytes() == _PNG_HEADER
    assert (
        c.up_b.saved_shot_paths[-1]
        .resolve()
        .is_relative_to((c.home_b / "logs" / "browser" / "screenshots").resolve())
    )
    assert c.up_b.saved_shot_paths[-1].read_bytes() == _PNG_HEADER

    # Symlink target on Host B must not be overwritten; Host B falls back to persistent dir.
    alice_sym = c.user_home_a / "sym" / "shot.png"
    outside = c.root / "do-not-overwrite.png"
    _ = outside.write_bytes(b"KEEP_ME")
    (c.user_home_b / "sym").mkdir(parents=True)
    (c.user_home_b / "sym" / "shot.png").symlink_to(outside)
    sym_shot = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 15,
            "method": "call_tool",
            "tool": "take_screenshot",
            "args": {"filePath": str(alice_sym), "host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert sym_shot["ok"] is True, sym_shot
    assert outside.read_bytes() == b"KEEP_ME"
    assert alice_sym.read_bytes() == _PNG_HEADER
    assert (
        c.up_b.saved_shot_paths[-1]
        .resolve()
        .is_relative_to((c.home_b / "logs" / "browser" / "screenshots").resolve())
    )

    # Auto-temp (>=2 MB): persisted under <home>/logs/browser/screenshots on both hosts.
    c.up_b.auto_temp_bytes = b"BIG_SHOT_DATA" * 16
    auto_shot = await _socket_roundtrip(
        c.chrome_sock_a,
        {
            "id": 16,
            "method": "call_tool",
            "tool": "take_screenshot",
            "args": {"host": "host-b"},
            "agent_id": str(_AGENT),
        },
    )
    assert auto_shot["ok"] is True, auto_shot
    assert not c.up_b.auto_temp_shot_paths[-1].exists()
    remote_persisted = sorted((c.home_b / "logs" / "browser" / "screenshots").glob("*.png"))
    local_persisted = sorted((c.home_a / "logs" / "browser" / "screenshots").glob("*.png"))
    assert len(remote_persisted) == 3 and len(local_persisted) == 1
    assert any(p.read_bytes() == c.up_b.auto_temp_bytes for p in remote_persisted)
    assert local_persisted[0].read_bytes() == c.up_b.auto_temp_bytes


async def _verify_nested_host_loop_guards(c: _Cluster) -> None:
    for sock_path, tool, args in (
        (c.chrome_sock_b, "list_pages", {"host": "host-a"}),
        (c.comp_sock_b, "cursor_position", {"host": "host-a"}),
    ):
        resp = await _socket_roundtrip(
            sock_path,
            {
                "id": 15,
                "method": "call_tool",
                "tool": tool,
                "args": args,
                "source_host": "host-a",
                "agent_id": str(_AGENT),
            },
        )
        assert resp["ok"] is False and "nested 'host'" in str(resp["error"])


def test_map_capture_target_path_maps_home_and_preserves_shared_paths() -> None:
    with tempfile.TemporaryDirectory(prefix="dmcp-map-", dir="/tmp") as tmp:
        caller_home = Path(tmp) / "alice"
        caller_home.mkdir()
        portable, local_dest = map_capture_target_path(
            str(caller_home / "shots" / "page.png"), caller_home=caller_home
        )
        assert portable == "~/shots/page.png"
        assert local_dest == caller_home / "shots" / "page.png"
        tilde_portable, tilde_local = map_capture_target_path(
            "~/shots/tilde.png", caller_home=caller_home
        )
        assert tilde_portable == "~/shots/tilde.png"
        assert tilde_local == caller_home / "shots" / "tilde.png"
        shared_portable, shared_local = map_capture_target_path(
            "/var/data/shared-shot.png", caller_home=caller_home
        )
        assert shared_portable == "/var/data/shared-shot.png"
        assert shared_local == Path("/var/data/shared-shot.png")
        for rel_path in ("shots/relative.png", "~alice/shots/page.png"):
            with pytest.raises(ValueError, match="absolute path"):
                _ = map_capture_target_path(rel_path, caller_home=caller_home)


def test_finish_chrome_screenshot_result_only_annotates_matching_block() -> None:
    with tempfile.TemporaryDirectory(prefix="dmcp-fmt-", dir="/tmp") as tmp:
        dest = Path(tmp) / "shot.png"
        artifact = encode_file_payload("shot.png", _PNG_HEADER)
        rewritten = finish_chrome_screenshot_result(
            {
                "content": [
                    {"type": "text", "text": "Header note."},
                    {"type": "text", "text": "Saved screenshot to /remote/shot.png."},
                ],
                "isError": False,
            },
            artifact,
            requested_path=dest,
            remote_path="/remote/shot.png",
        )
        content = rewritten["content"]
        assert is_object_list(content)
        assert is_object_dict(content[0]) and content[0]["text"] == "Header note."
        assert is_object_dict(content[1])
        assert content[1]["text"] == (
            f"Saved screenshot to {dest}.\nRemote copy saved to /remote/shot.png."
        )


async def test_two_host_chrome_and_computer_round_trip(
    unused_tcp_port_factory: Callable[[], int],
    audit_log: AuditLog,
) -> None:
    ports = [unused_tcp_port_factory() for _ in range(4)]
    async with _two_host_cluster(*ports) as cluster:
        assert len(COMPUTER_TOOLS) == 23
        for decl in COMPUTER_TOOLS:
            schema = decl["input_schema"]
            assert is_object_dict(schema) and is_object_dict(schema["properties"])
            assert "host" in schema["properties"]
        list_resp = await _socket_roundtrip(
            cluster.chrome_sock_a, {"id": 0, "method": "list_tools"}
        )
        chrome_tools = list_resp["result"]
        assert list_resp["ok"] is True and is_object_list(chrome_tools)
        assert any(
            is_object_dict(tool) and tool.get("name") == "renew_page" for tool in chrome_tools
        )
        for chrome_decl in chrome_tools:
            assert is_object_dict(chrome_decl)
            schema = chrome_decl["inputSchema"]
            assert is_object_dict(schema) and is_object_dict(schema["properties"])
            assert "host" in schema["properties"]

        await _verify_local_and_headless_computer(cluster)
        await _verify_remote_computer_dual_save(cluster, audit_log)
        await _verify_chrome_pages_and_uploads(cluster)
        await _verify_chrome_dual_screenshots(cluster)
        await _verify_nested_host_loop_guards(cluster)
