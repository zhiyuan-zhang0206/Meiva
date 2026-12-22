"""One Bridge per machine: its unit, the sessions it follows, and waiting for a message."""

from __future__ import annotations

import asyncio
import plistlib
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.external_bridge.wire import (
    BRIDGE_BINDINGS,
    BRIDGE_HINTS,
    BridgeBinding,
    BridgeBindings,
    BridgeHint,
)
from base.host.boundary.untyped import object_of
from meiva_meta_harness.external_bridge.cli import build_parser, make_token_provider
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeHost
from meiva_meta_harness.external_bridge.core.follow import follow_bindings
from meiva_meta_harness.external_bridge.core.inbox_wait import NotClaimedError, wait_for_inbox
from meiva_meta_harness.external_bridge.launch_agent import (
    BRIDGE_LABEL,
    BridgeLaunch,
    render_bridge_plist,
)

_OBJ = TypeAdapter(dict[str, object])
_URL = "http://127.0.0.1:8280/bridge/v1"


def _binding(index: int) -> BridgeBinding:
    return BridgeBinding(
        agent_uuid=UUID(f"0190a000-0000-7000-8000-{index:012d}"),
        binding_id=f"{index:032x}",
        generation=1,
        provider="claude_code",
        native_session_id=f"session-{index}",
    )


def test_unit_runs_the_installed_release_and_keeps_the_harness_homes(tmp_path: Path) -> None:
    release = tmp_path / "releases" / "rel-1" / "bin"
    release.mkdir(parents=True)
    (tmp_path / "current").symlink_to(release.parent)
    launch = BridgeLaunch(_URL, tmp_path / "local-mcp.token", tmp_path / "state")
    raw = render_bridge_plist(
        launch,
        python_bin=tmp_path / "current" / "bin" / "python",
        user_home=tmp_path,
        environ={
            "LANG": "C",
            "PATH": "/usr/local/bin:/usr/bin",
            "CLAUDE_CONFIG_DIR": "/custom/claude",
            "CODEX_HOME": "",
            "MEIVA_HOME": "/unused",
        },
    )
    payload = _OBJ.validate_python(object_of(plistlib.loads, raw))
    assert payload["Label"] == BRIDGE_LABEL
    assert (payload["LimitLoadToSessionType"], payload["KeepAlive"]) == ("Aqua", True)
    assert payload["EnvironmentVariables"] == {
        "HOME": str(tmp_path.resolve()),
        "LANG": "C",
        "PATH": "/usr/local/bin:/usr/bin",
        "CLAUDE_CONFIG_DIR": "/custom/claude",
    }
    program = TypeAdapter(list[str]).validate_python(payload["ProgramArguments"])
    assert program[0] == str(release.resolve() / "python")
    assert program[-6:] == list(launch.arguments())
    parsed = build_parser().parse_args(program[-6:])
    assert object_of(getattr, parsed, "token_file") == launch.token_file


def test_token_file_is_read_on_every_request(tmp_path: Path) -> None:
    token_file = tmp_path / "local-mcp.token"
    read = make_token_provider(token_file)
    _ = token_file.write_text("")
    with pytest.raises(ValueError, match="Token file is empty"):
        _ = read()
    _ = token_file.write_text("rotated\n")
    assert read() == "rotated"


async def test_sessions_come_and_go_without_disturbing_each_other() -> None:
    one, two, broken = _binding(1), _binding(2), _binding(3)
    feed: list[list[BridgeBinding] | httpx.HTTPError] = [
        [one, broken],
        httpx.ConnectError("Host restarting"),
        [one, two, broken],
        [two, broken],
    ]
    log: list[tuple[str, str]] = []
    done = asyncio.Event()

    async def bindings() -> list[BridgeBinding]:
        if not feed:
            done.set()
            return [two, broken]
        reply = feed.pop(0)
        if isinstance(reply, httpx.HTTPError):
            raise reply
        return reply

    async def serve(binding: BridgeBinding) -> None:
        log.append(("start", binding.native_session_id))
        if binding == broken:
            raise RuntimeError("fixture session failure")
        try:
            await asyncio.Event().wait()
        finally:
            log.append(("stop", binding.native_session_id))

    async def sleep(_seconds: float) -> None:
        await asyncio.sleep(0)

    follower = asyncio.create_task(follow_bindings(bindings, serve, sleep=sleep))
    async with asyncio.timeout(5):
        _ = await done.wait()
    assert [row for row in log if row[1] != "session-3"] == [
        ("start", "session-1"),
        ("start", "session-2"),
        ("stop", "session-1"),
    ]
    assert log.count(("start", "session-3")) > 1
    _ = follower.cancel()
    with pytest.raises(asyncio.CancelledError):
        await follower
    assert log[-1] == ("stop", "session-2")


class _HintHost:
    """A Host that restarts once while the wait is open, then reports a message."""

    def __init__(self) -> None:
        self.streams = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer machine"
        if request.url.path == BRIDGE_BINDINGS:
            if self.streams == 1:
                self.streams += 1
                return httpx.Response(502)
            return httpx.Response(
                200, text=BridgeBindings(bindings=[_binding(1)]).model_dump_json()
            )
        assert request.url.path == BRIDGE_HINTS
        self.streams += 1
        unread = [0, 0] if self.streams == 1 else [0, 2]
        frames = "".join(
            "data: "
            + BridgeHint(
                binding_id=_binding(1).binding_id,
                generation=1,
                inbox_watermark=index,
                unread=count,
                event_watermark=0,
            ).model_dump_json()
            + "\n\n"
            for index, count in enumerate(unread)
        )
        return httpx.Response(200, text=frames)


async def test_wait_ends_with_the_first_unread_message_across_a_host_restart() -> None:
    server = _HintHost()
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    async with httpx.AsyncClient(transport=httpx.MockTransport(server.handle)) as http:
        host = BridgeHost(_URL, lambda: "machine", http)
        assert await wait_for_inbox(host, _binding(1).agent_uuid, sleep=sleep) == 2
        assert len(pauses) == 2
        with pytest.raises(NotClaimedError):
            _ = await wait_for_inbox(host, _binding(9).agent_uuid, sleep=sleep)
