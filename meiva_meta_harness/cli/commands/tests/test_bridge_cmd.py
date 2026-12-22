from __future__ import annotations

import io
import json
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import UUID

from base.api_contracts.external_bridge.wire import (
    BRIDGE_BINDINGS,
    BridgeBinding,
    BridgeBindings,
    BridgeHint,
)
from meiva_meta_harness.cli.commands.bridge import (
    cmd_bridge_chatgpt,
    cmd_bridge_install,
    cmd_bridge_wait,
)
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime
from meiva_meta_harness.cli.database.tests.command_inputs import inert_terminal
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file
from meiva_meta_harness.host.system.tests.fake_commands import (
    DARWIN_ARM64,
    FakeCommands,
    Reply,
    fake_host,
)

_AGENT = UUID("0190a000-0000-7000-8000-000000000003")
_BINDING = BridgeBinding(
    agent_uuid=_AGENT,
    binding_id="a" * 32,
    generation=1,
    provider="claude_code",
    native_session_id="0190a000-0000-4826-8e42-37895eeae2c5",
)


class _Host(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.headers["Authorization"] != "Bearer machine-token":
            self.send_error(401)
            return
        if self.path == BRIDGE_BINDINGS:
            body = BridgeBindings(bindings=[_BINDING]).model_dump_json()
        else:
            hint = BridgeHint(
                binding_id=_BINDING.binding_id,
                generation=1,
                inbox_watermark=7,
                unread=2,
                event_watermark=0,
            )
            body = f"data: {hint.model_dump_json()}\n\n"
        self.send_response(200)
        self.end_headers()
        _ = self.wfile.write(body.encode())


@contextmanager
def _serving(runtime: CommandRuntime) -> Generator[None]:
    server = HTTPServer(("127.0.0.1", 0), _Host)
    home = runtime.host_home
    home.mkdir(parents=True)
    config = {
        "node": "mini",
        "deploy": {
            "python_bin": "/opt/toolchain/bin/python3.12",
            "uv_bin": "/opt/toolchain/bin/uv",
            "host_label": "meiva.host.mini",
            "browser_port": server.server_port,
            "host": {"browser_session_db": str(home / "sessions.sqlite3")},
        },
    }
    _ = (home / "host.json").write_text(json.dumps(config))
    _ = local_mcp_token_file(home).write_text("machine-token\n")
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _output(runtime: CommandRuntime) -> tuple[str, str]:
    terminal = runtime.terminal
    assert isinstance(terminal.stdout, io.StringIO) and isinstance(terminal.stderr, io.StringIO)
    return terminal.stdout.getvalue(), terminal.stderr.getvalue()


def test_wait_reports_the_unread_messages_of_the_claimed_agent(
    command_runtime: CommandRuntime,
) -> None:
    with _serving(command_runtime):
        assert cmd_bridge_wait(command_runtime, _AGENT) == 0
    out, err = _output(command_runtime)
    assert out.startswith("2 unread Meiva message(s)") and not err


def test_wait_names_an_agent_no_session_has_claimed(command_runtime: CommandRuntime) -> None:
    with _serving(command_runtime):
        assert cmd_bridge_wait(command_runtime, UUID(int=5)) == 1
    out, err = _output(command_runtime)
    assert "is not claimed" in err and not out


def test_install_names_the_platform_it_needs(command_runtime: CommandRuntime) -> None:
    assert cmd_bridge_install(command_runtime) == 1
    assert "for macOS" in _output(command_runtime)[1]


def _on_a_mac(runtime: CommandRuntime, commands: FakeCommands) -> CommandRuntime:
    commands.on(("launchctl", "managername"), Reply("Aqua\n"), repeat=True)
    commands.on(("launchctl",), Reply(), repeat=True)
    return replace(
        runtime, host=fake_host(commands, platform=DARWIN_ARM64, uid=501), terminal=inert_terminal()
    )


def _codex_command(runtime: CommandRuntime) -> Path:
    return runtime.session.user_home.resolve() / ".meiva" / "bridge" / "bin" / "codex"


def test_chatgpt_is_connected_for_good_and_disconnected_again(
    command_runtime: CommandRuntime,
) -> None:
    commands = FakeCommands()
    runtime = _on_a_mac(command_runtime, commands)
    command = _codex_command(runtime)
    plist = runtime.session.user_home / "Library" / "LaunchAgents" / "meiva.chatgpt.plist"
    with _serving(runtime):
        assert cmd_bridge_chatgpt(runtime, "always") == 0
        assert str(command) in plist.read_text()
        assert command.stat().st_mode & 0o777 == 0o700
        assert str(runtime.host_home / "current" / ".venv") in command.read_text()
        assert ("launchctl", "bootstrap", "gui/501", str(plist)) in commands.argvs

        assert cmd_bridge_chatgpt(runtime, "never") == 0
        assert not plist.exists()
        assert commands.argvs[-1] == ("launchctl", "unsetenv", "CODEX_CLI_PATH")


def test_chatgpt_is_opened_connected_once_unless_it_is_open(
    command_runtime: CommandRuntime,
) -> None:
    commands = FakeCommands()
    commands.on(("pgrep",), Reply("4242\n"), Reply(returncode=1))
    commands.on(("open",), Reply())
    runtime = _on_a_mac(command_runtime, commands)
    with _serving(runtime):
        assert cmd_bridge_chatgpt(runtime, "once") == 1
        assert "ChatGPT is open" in _output(runtime)[1]
        assert cmd_bridge_chatgpt(runtime, "once") == 0
    variable = f"CODEX_CLI_PATH={_codex_command(runtime)}"
    assert commands.argvs[-1] == ("open", "-a", "ChatGPT", "--env", variable)
