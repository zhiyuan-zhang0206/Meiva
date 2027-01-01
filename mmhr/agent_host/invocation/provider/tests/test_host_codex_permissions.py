import asyncio
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, cast
from uuid import UUID

import pytest

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import (
    ProcessHomes,
    closed_cli_environment,
    process_environment,
)
from mmhr.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.provider.session_open import open_host_codex_session
from mmhr.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings


class _TransportWithEnviron(Protocol):
    _environ: dict[str, str]


@pytest.fixture
def executable(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "codex"
    _ = path.write_text("#!/bin/sh\nexit 1\n")
    path.chmod(0o700)
    return path


@pytest.mark.parametrize("full_access", [False, True])
def test_host_codex_bypass_requires_full_access_opt_in(executable: Path, full_access: bool) -> None:
    root = executable.parent
    endpoint = "http://localhost:18280/mcp/local"
    config = open_host_codex_session(
        HostHarnessConfig(
            Harness.CODEX,
            root,
            {"HOME": str(root)},
            executable,
            root,
            harness_skip_permissions=full_access,
            bridge_mcp_urls=(endpoint,),
            meiva_home=Path("/meiva-home"),
            settings=prompt_settings(),
        ),
        system_clock(),
    ).config

    assert config.approval_policy == "never"
    assert config.denied_mcp_urls == (endpoint,)
    assert (config.sandbox, config.approval_decision) == (
        ("danger-full-access", "accept") if full_access else ("workspace-write", "decline")
    )
    bypass = ("--dangerously-bypass-approvals-and-sandbox",) if full_access else ()
    overrides = (
        (
            "-c",
            'approval_policy="never"',
            "-c",
            'sandbox_mode="danger-full-access"',
            "-c",
            'web_search="live"',
        )
        if full_access
        else ()
    )
    assert config.command() == (
        str(executable),
        *bypass,
        "app-server",
        "--listen",
        "stdio://",
        *overrides,
    )
    for arg in config.session_command():
        assert all(
            marker not in arg
            for marker in ("default_permissions", "permissions.", "meiva-managed-")
        )


def test_codex_session_runs_on_the_default_home_and_no_credential(
    executable: Path,
) -> None:
    root = executable.parent
    user_home = root / "user"
    user_home.mkdir(exist_ok=True)
    host_home = root / "host"
    meiva_home = root / "meiva"
    hostile = {
        "HOME": str(root),
        "PATH": "/usr/bin:/bin",
        "CODEX_HOME": str(root / "custom-codex"),
        "OPENAI_API_KEY": "fixture-key",
        "CLAUDE_CODE_OAUTH_TOKEN": "fixture-token",
    }
    recipe = process_environment(
        ProcessKind.EXTERNAL_CLI,
        environ=hostile,
        homes=ProcessHomes(user_home, host_home, meiva_home),
        launch_facts={},
        harness=Harness.CODEX.value,
    )
    closed = closed_cli_environment(Harness.CODEX.value, recipe=recipe)
    session = open_host_codex_session(
        HostHarnessConfig(
            Harness.CODEX,
            root,
            closed,
            executable,
            root / ".codex",
            meiva_home=Path("/meiva-home"),
            settings=prompt_settings(),
        ),
        system_clock(),
    )
    transport = session._transport
    child = cast(_TransportWithEnviron, transport)._environ
    assert child["HOME"] == str(user_home)
    assert "CODEX_HOME" not in child
    assert "OPENAI_API_KEY" not in child
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in child


def test_codex_inherits_the_turn_bound_sdk_environment(executable: Path) -> None:
    root = executable.parent
    tools = HostToolLaunch(
        root / "sdk.sock",
        Path(sys.executable),
        UUID("0190a000-0000-7000-8000-000000000001"),
        lambda _: nullcontext(),
        may_send=False,
    )
    session = open_host_codex_session(
        HostHarnessConfig(
            Harness.CODEX,
            root,
            {"HOME": str(root)},
            executable,
            root,
            tools=tools,
            meiva_home=root / "meiva-home",
            harness_skip_permissions=True,
            settings=prompt_settings(),
        ),
        system_clock(),
    )

    env = cast(_TransportWithEnviron, session._transport)._environ
    assert Path(env["MEIVA_PYTHON"]).is_file()
    assert env["MEIVA_PYTHON_EXECUTABLE"] == sys.executable
    assert env["MEIVA_HOST_SDK_SOCKET"] == str(tools.socket_path)
    assert env["MEIVA_AGENT_ID"] == str(tools.agent_id)
    assert env["MEIVA_WORKSPACE"] == str(root)
    assert env["MEIVA_EXTERNAL_TOOL"] == "1"
    assert session.config.developer_instructions is not None
    assert "meiva.self.AGENT_ID" in session.config.developer_instructions
    assert "integer alias (e.g. `228`) or a UUID" in session.config.developer_instructions
    assert "meiva.self.WORKSPACE" in session.config.developer_instructions
    assert "$MEIVA_WORKSPACE" in session.config.developer_instructions
    assert "$MEIVA_AGENT_ID" in session.config.developer_instructions
    assert "meiva.agents.send_message" not in session.config.developer_instructions


_NODE_CODE_MODE = """
import os
from pathlib import Path
import meiva

assert 'MEIVA_DB_URL' not in os.environ
assert Path(meiva.__file__).resolve().is_relative_to(Path(os.environ['MEIVA_PYTHON']).parents[4])
meiva.help()
for namespace in (meiva.self, meiva.agents, meiva.ui, meiva.files, meiva.schedules):
    meiva.help(namespace)
assert meiva.self.ALIAS == 42
assert str(meiva.self.AGENT_ID) == '0190a000-0000-7000-8000-000000000001'
assert meiva.self.WORKSPACE == Path(os.environ['MEIVA_HOME']) / 'workspaces' / os.environ['MEIVA_AGENT_ID']
assert not meiva.agents.list_agents(limit=20).agents
assert meiva.agents.get_status(43).status == 'idling'
assert meiva.agents.get_last_message(43).text == 'last'
for _ in range(2):
    meiva.agents.send_message(43, 'hello', operation_key='send')
    assert meiva.agents.spawn('task', config_overlay={'llm_model': 'approved'}, label='worker').alias == 44
    assert meiva.agents.interrupt(43, 'reason', operation_key='interrupt')
    assert meiva.ui.ask([{'title': 'Which option?'}], operation_key='ask') == [1]
meiva.ui.close_question(1)
"""


async def test_code_mode_sdk_without_settings_or_postgres(tmp_path: Path) -> None:
    # A Unix socket path is limited to about 100 bytes, so the listener lives under /tmp.
    with TemporaryDirectory(prefix="meiva-code-mode-", dir="/tmp") as directory:
        await _code_mode_round_trip(tmp_path.resolve(), Path(directory) / "s")


async def _code_mode_round_trip(work: Path, socket: Path) -> None:
    agent = UUID("0190a000-0000-7000-8000-000000000001")
    tools = HostToolLaunch(socket, Path(sys.executable), agent, lambda _: nullcontext())
    replies: dict[str, dict[str, object]] = {
        "identity": {
            "result": "identity",
            "agent": "0190a000-0000-7000-8000-000000000001",
            "alias": 42,
        },
        "read_agents": {
            "result": "agent_directory",
            "agents": [],
            "next_cursor": None,
            "unavailable_hosts": [],
        },
        "agent_status": {
            "result": "agent_status",
            "status": "idling",
            "agent": {"uuid": "0190a000-0000-7000-8000-000000000043", "alias": 43, "label": "Peer"},
        },
        "agent_last_message": {
            "result": "agent_last_message",
            "text": "last",
            "agent": {"uuid": "0190a000-0000-7000-8000-000000000043", "alias": 43, "label": "Peer"},
        },
        "send": {"result": "delivered"},
        "spawn": {
            "result": "spawned",
            "agent": "0190a000-0000-7000-8000-000000000044",
            "alias": 44,
        },
        "agent_interrupt": {"result": "agent_interrupt", "interrupted": True},
        "ask_user": {"result": "questions_asked", "ids": [1]},
        "close_user_question": {"result": "question_closed"},
    }
    effects: dict[str, list[object]] = {action: [] for action in replies}

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = object_of(json.loads, await reader.readline())
            assert is_object_dict(request)
            action = str(request["action"])
            effects[action].append(request)
            writer.write(json.dumps(replies[action]).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    env = {
        "HOME": str(work),
        "MEIVA_HOME": str(work),
        "PATH": "/usr/bin:/bin",
        **tools.environment(),
    }
    _ = (work / "meiva.py").write_text("raise RuntimeError('workspace shadowed the SDK')\n")
    async with await asyncio.start_unix_server(handle, socket):
        child = await asyncio.create_subprocess_exec(
            env["MEIVA_PYTHON"],
            "-c",
            _NODE_CODE_MODE,
            cwd=work,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(15):
            _, stderr = await child.communicate()
    assert child.returncode == 0, stderr.decode()
    for action, key in {
        "send": "send",
        "agent_interrupt": "interrupt",
        "ask_user": "ask",
    }.items():
        first, retry = effects[action]
        assert first == retry and isinstance(first, dict) and first["operation_key"] == key
    first_spawn, retry_spawn = effects["spawn"]
    assert first_spawn == retry_spawn and isinstance(first_spawn, dict)
    assert "operation_key" not in first_spawn
    assert effects["close_user_question"] == [{"action": "close_user_question", "id": 1}]
