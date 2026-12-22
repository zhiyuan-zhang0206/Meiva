"""The Codex the ChatGPT app starts: one App Server for the app's pipe and the Bridge's socket."""

from __future__ import annotations

import asyncio
import json
import plistlib
import sys
from asyncio.subprocess import PIPE
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from pydantic import TypeAdapter
from websockets.asyncio.client import unix_connect

from base.host.boundary.untyped import object_of
from meiva_meta_harness.external_bridge import chatgpt_codex
from meiva_meta_harness.external_bridge.chatgpt_launch import (
    CHATGPT_LABEL,
    render_chatgpt_plist,
    render_codex_command,
)

# Answers every message with its size to every connection, the way an App Server broadcasts a turn.
_FAKE_CODEX = """\
#!{python}
import asyncio, sys
from websockets.asyncio.server import broadcast, serve

if "--listen" not in sys.argv:
    print("ran", *sys.argv[1:])
    raise SystemExit(3)

clients = set()

async def session(connection):
    clients.add(connection)
    async for message in connection:
        broadcast(clients, str(len(message)))

async def main():
    path = sys.argv[-1].removeprefix("unix://")
    async with serve(session, unix=True, path=path, max_size=None):
        await asyncio.Event().wait()

asyncio.run(main())
"""


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ("-c features.x=true app-server --analytics-default-enabled -c features.y=true", True),
        ("--version", False),
        ("-c features.x=true exec-server --remote https://example.test", False),
        ("app-server --listen stdio://", False),
        ("app-server --stdio", False),
        ("app-server --analytics-default-enabled --startup-oauth --startup-client-info {}", False),
        ("app-server --print-startup-config", False),
        ("app-server daemon start", False),
        ("app-server --help", False),
    ],
)
def test_only_the_app_server_on_the_apps_pipe_is_shared(arguments: str, expected: bool) -> None:
    assert chatgpt_codex.serves_the_app(arguments.split()) is expected


@asynccontextmanager
async def _started(
    directory: Path, arguments: Sequence[str]
) -> AsyncGenerator[asyncio.subprocess.Process]:
    codex = directory / "fake-codex"
    _ = codex.write_text(_FAKE_CODEX.format(python=sys.executable))
    codex.chmod(0o700)
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-I", chatgpt_codex.__file__, str(directory / "s"), str(codex)),
        *arguments,
        stdin=PIPE,
        stdout=PIPE,
        limit=2**26,
    )
    try:
        async with asyncio.timeout(30):
            yield process
    finally:
        if process.returncode is None:
            process.kill()
            _ = await process.wait()


async def test_app_and_bridge_share_one_app_server_that_ends_with_the_app() -> None:
    with TemporaryDirectory(prefix="cdx-") as short_dir:
        directory = Path(short_dir)
        async with _started(directory, ["app-server"]) as process:
            assert process.stdin is not None and process.stdout is not None
            # Larger than one WebSocket frame an App Server accepts.
            line = json.dumps({"image": "x" * 20_000_000}).encode() + b"\n"
            process.stdin.write(line)
            assert await process.stdout.readline() == b"%d\n" % len(line)

            socket = directory / "s" / f"{process.pid}.sock"
            async with unix_connect(str(socket)) as bridge:
                await bridge.send("hello")
                assert await bridge.recv() == "5"
                assert await process.stdout.readline() == b"5\n"

            process.stdin.close()
            assert await process.stdout.read() == b""
            _ = await process.wait()
            while socket.exists():
                await asyncio.sleep(0.01)


async def test_app_sees_its_app_server_end() -> None:
    with TemporaryDirectory(prefix="cdx-") as short_dir:
        async with _started(Path(short_dir), ["app-server"]) as process:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(b"{}\n")
            assert await process.stdout.readline() == b"3\n"
            process.terminate()
            _ = await process.wait()
            assert await process.stdout.read() == b""


async def test_any_other_codex_command_runs_unchanged() -> None:
    with TemporaryDirectory(prefix="cdx-") as short_dir:
        async with _started(Path(short_dir), ["app-server", "--startup-oauth"]) as process:
            out, _ = await process.communicate()
        assert (process.returncode, out) == (3, b"ran app-server --startup-oauth\n")


async def test_command_runs_the_release_program_or_else_the_apps_codex(tmp_path: Path) -> None:
    def script(path: Path, body: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o700)
        return path

    codex = script(tmp_path / "bundled", 'echo "bundled $*"')
    venv = tmp_path / "with space" / ".venv"
    text = render_codex_command(venv=venv, sockets_dir=tmp_path / "s")
    (given,) = [row for row in text.splitlines() if row.startswith("codex=")]
    command = script(tmp_path / "codex", text.replace(given, f"codex='{codex}'"))

    async def answer() -> str:
        process = await asyncio.create_subprocess_exec(str(command), "app-server", stdout=PIPE)
        out, _ = await process.communicate()
        return out.decode().strip()

    _ = script(venv / "bin" / "python", 'echo "release $*"')
    assert await answer() == "bundled app-server"
    program = venv / "lib/python3.12/site-packages/meiva_meta_harness/external_bridge"
    program = script(program / "chatgpt_codex.py", "")
    assert await answer() == f"release -I -B {program} {tmp_path / 's'} {codex} app-server"


def test_login_agent_names_the_command_to_every_app(tmp_path: Path) -> None:
    raw = render_chatgpt_plist(command=tmp_path / "codex", logs_dir=tmp_path)
    payload = TypeAdapter(dict[str, object]).validate_python(object_of(plistlib.loads, raw))
    assert payload["Label"] == CHATGPT_LABEL
    # A release activation moves every `meiva.bridge.*` unit to a Python interpreter.
    assert not CHATGPT_LABEL.startswith("meiva.bridge.")
    assert payload["ProgramArguments"] == [
        *("/bin/launchctl", "setenv", "CODEX_CLI_PATH", str(tmp_path / "codex"))
    ]
    assert (payload["RunAtLoad"], payload["LimitLoadToSessionType"]) == (True, "Aqua")
