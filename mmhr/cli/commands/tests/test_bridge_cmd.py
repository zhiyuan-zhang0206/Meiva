from __future__ import annotations

import io
import json
import plistlib
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from mmhr.cli.commands.bridge import (
    cmd_bridge_chatgpt,
    cmd_bridge_install,
)
from mmhr.cli.database.runtime import CommandRuntime
from mmhr.cli.database.tests.command_inputs import command_runtime as command_runtime
from mmhr.cli.database.tests.command_inputs import inert_terminal
from mmhr.host.host_bootstrap import local_mcp_token_file
from mmhr.host.system.tests.fake_commands import (
    DARWIN_ARM64,
    FakeCommands,
    Reply,
    fake_host,
)


def _configure(runtime: CommandRuntime, *, meiva_home: Path | None = None) -> None:
    home = runtime.host_home
    home.mkdir(parents=True)
    config = {
        "node": "mini",
        "cluster": "main",
        "deploy": {
            "python_bin": "/opt/toolchain/bin/python3.12",
            "uv_bin": "/opt/toolchain/bin/uv",
            "host_label": "meiva.host.mini",
            "meiva_home": None if meiva_home is None else str(meiva_home),
            "browser_port": 8280,
            "host": {"browser_session_db": str(home / "sessions.sqlite3")},
        },
    }
    _ = (home / "host.json").write_text(json.dumps(config))


def _output(runtime: CommandRuntime) -> tuple[str, str]:
    terminal = runtime.terminal
    assert isinstance(terminal.stdout, io.StringIO) and isinstance(terminal.stderr, io.StringIO)
    return terminal.stdout.getvalue(), terminal.stderr.getvalue()


def test_install_names_the_platform_it_needs(command_runtime: CommandRuntime) -> None:
    assert cmd_bridge_install(command_runtime) == 1
    assert "for macOS" in _output(command_runtime)[1]


_NOT_LOADED = Reply("Could not find service", returncode=113)


def _on_a_mac(runtime: CommandRuntime, commands: FakeCommands) -> CommandRuntime:
    commands.on(("launchctl", "managername"), Reply("Aqua\n"), repeat=True)
    commands.on(("launchctl", "print"), _NOT_LOADED, repeat=True)
    commands.on(("launchctl",), Reply(), repeat=True)
    return replace(
        runtime, host=fake_host(commands, platform=DARWIN_ARM64, uid=501), terminal=inert_terminal()
    )


@pytest.mark.parametrize("helper_ready", [False, True])
def test_bridge_install_requires_the_launcher_before_reloading(
    command_runtime: CommandRuntime, helper_ready: bool
) -> None:
    commands = FakeCommands()
    runtime = _on_a_mac(command_runtime, commands)
    _configure(runtime)
    _ = local_mcp_token_file(runtime.host_home).write_text("fixture-token")
    user = runtime.session.user_home.resolve()
    launcher = (
        user / ".meiva/helper/MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper"
    )
    plist = user / "Library/LaunchAgents/meiva.bridge.local.plist"
    if helper_ready:
        launcher.parent.mkdir(parents=True)
        launcher.touch(mode=0o700)

    assert cmd_bridge_install(runtime) == (0 if helper_ready else 1)

    if helper_ready:
        doc = TypeAdapter(dict[str, object]).validate_python(plistlib.loads(plist.read_bytes()))
        assert TypeAdapter(list[str]).validate_python(doc["ProgramArguments"])[:3] == [
            str(launcher),
            "--run",
            "--",
        ]
        assert ("launchctl", "bootstrap", "gui/501", str(plist)) in commands.argvs
    else:
        assert "meiva permissions update-helper" in _output(runtime)[1]
        assert not plist.exists()
        assert all(argv[1] != "bootstrap" for argv in commands.argvs)


def test_bridge_install_keeps_direct_start_for_an_unprovisioned_custom_home(
    tmp_path: Path, command_runtime: CommandRuntime
) -> None:
    commands = FakeCommands()
    runtime = _on_a_mac(command_runtime, commands)
    _configure(runtime, meiva_home=tmp_path / "dev-home")
    _ = local_mcp_token_file(runtime.host_home).write_text("fixture-token")

    assert cmd_bridge_install(runtime) == 0

    plist = runtime.session.user_home / "Library/LaunchAgents/meiva.bridge.local.plist"
    doc = TypeAdapter(dict[str, object]).validate_python(plistlib.loads(plist.read_bytes()))
    argv = TypeAdapter(list[str]).validate_python(doc["ProgramArguments"])
    assert argv[:2] == [runtime.host.platform.executable, "-I"]


def _codex_command(runtime: CommandRuntime) -> Path:
    return runtime.session.user_home.resolve() / ".meiva" / "bridge" / "bin" / "codex"


def test_chatgpt_is_connected_for_good_and_disconnected_again(
    command_runtime: CommandRuntime,
) -> None:
    commands = FakeCommands()
    runtime = _on_a_mac(command_runtime, commands)
    command = _codex_command(runtime)
    plist = runtime.session.user_home / "Library" / "LaunchAgents" / "meiva.chatgpt.plist"
    _configure(runtime)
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
    _configure(runtime)
    assert cmd_bridge_chatgpt(runtime, "once") == 1
    assert "ChatGPT is open" in _output(runtime)[1]
    assert cmd_bridge_chatgpt(runtime, "once") == 0
    variable = f"CODEX_CLI_PATH={_codex_command(runtime)}"
    assert commands.argvs[-1] == ("open", "-a", "ChatGPT", "--env", variable)


def test_reconnecting_waits_for_the_loaded_job_before_loading_it_again(
    command_runtime: CommandRuntime,
) -> None:
    commands = FakeCommands()
    commands.on(("launchctl", "print"), Reply("\tstate = running\n\tpid = 4242\n"), _NOT_LOADED)
    commands.on(("kill", "-0"), Reply(), Reply(returncode=1))
    runtime = _on_a_mac(command_runtime, commands)
    _configure(runtime)

    assert cmd_bridge_chatgpt(runtime, "always") == 0

    steps = [argv[1] if argv[0] == "launchctl" else argv[0] for argv in commands.argvs]
    assert steps == [
        "managername",
        "print",
        "bootout",
        "kill",
        "kill",
        "print",
        "bootstrap",
        "kickstart",
    ]
