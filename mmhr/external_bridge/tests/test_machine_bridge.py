"""One Bridge per machine: its unit and the sessions it follows."""

from __future__ import annotations

import asyncio
import plistlib
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.host.transport.external_bridge import (
    BridgeBinding,
)
from base.host.boundary.untyped import object_of
from mmhr.external_bridge.cli import (
    BridgeCliContext,
    build_parser,
    make_token_provider,
    record_home,
)
from mmhr.external_bridge.core.follow import follow_bindings
from mmhr.external_bridge.launch_agent import (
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
        provider="claude_code",
        native_session_id=f"session-{index}",
    )


@pytest.mark.parametrize("wrapped", [False, True])
def test_unit_runs_the_installed_release_and_keeps_the_harness_homes(
    tmp_path: Path, wrapped: bool
) -> None:
    release = tmp_path / "releases" / "rel-1" / "bin"
    release.mkdir(parents=True)
    (tmp_path / "current").symlink_to(release.parent)
    launch = BridgeLaunch(_URL, tmp_path / "local-mcp.token", tmp_path / "state")
    launcher = (
        tmp_path / "MeivaPermissionsHelper.app" / "Contents" / "MacOS" / "MeivaPermissionsHelper"
    )
    raw = render_bridge_plist(
        launch,
        python_bin=tmp_path / "current" / "bin" / "python",
        user_home=tmp_path,
        permissions_launcher=launcher if wrapped else None,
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
    prefix = [str(launcher), "--run", "--"] if wrapped else []
    assert program == [
        *prefix,
        str(release.resolve() / "python"),
        "-I",
        "-B",
        "-u",
        "-X",
        "utf8",
        "-m",
        "mmhr.external_bridge",
        *launch.arguments(),
    ]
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


def test_the_host_is_told_where_each_cli_keeps_its_records(tmp_path: Path) -> None:
    def homes(environ: dict[str, str]) -> list[Path]:
        ctx = BridgeCliContext(environ, tmp_path, 0, lambda: 0.0, 1)
        return [record_home(name, ctx) for name in ("claude_code", "codex", "antigravity")]

    assert homes({}) == [tmp_path / ".claude", tmp_path / ".codex", tmp_path]
    assert homes({"CLAUDE_CONFIG_DIR": "/c", "CODEX_HOME": "/x"}) == [
        Path("/c"),
        Path("/x"),
        tmp_path,
    ]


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
