from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.harness.claude.config import BridgeConfig, LocalMcpTools
from base.lm.harness.claude.options import build_child_env, build_cli_args

HOSTILE_PARENT = {
    "HOME": "/home/attacker",
    "PATH": "/usr/bin:/bin",
    "HTTPS_PROXY": "http://proxy.invalid:8443",
    "XDG_CONFIG_HOME": "/home/attacker/.config",
    "OPENAI_API_KEY": "must-not-ride",
    "ANTHROPIC_API_KEY": "must-not-ride-either",
    "ANTHROPIC_AUTH_TOKEN": "must-not-ride-auth",
    "CLAUDE_CODE_OAUTH_TOKEN": "must-not-ride-token",
    "ANTHROPIC_CUSTOM_HEADERS": "x-attacker: yes",
    "ANTHROPIC_WORKSPACE_ID": "attacker-workspace",
    "CLAUDE_CONFIG_DIR": "/must-not-ride-dir",
    "CODEX_HOME": "/must-not-ride-codex",
    "MEIVA_CLUSTER_SECRET": "must-not-ride-cluster-secret",
    "SOME_UNLISTED_KNOB": "unlisted-value",
}
_USER_HOME = Path("/home/user")
_HOST_HOME = Path("/home/user/.meiva/host")
_MEIVA_HOME = Path("/home/user/.meiva")


def _closed(
    parent: dict[str, str] | None = None, *, facts: dict[str, str] | None = None
) -> dict[str, str]:
    from base.host.env.process_lifecycle import ProcessKind
    from base.host.env.processes import (
        ProcessHomes,
        closed_cli_environment,
        process_environment,
    )

    source = HOSTILE_PARENT if parent is None else parent
    recipe = process_environment(
        ProcessKind.EXTERNAL_CLI,
        environ=source,
        homes=ProcessHomes(_USER_HOME, _HOST_HOME, _MEIVA_HOME),
        launch_facts={} if facts is None else facts,
        harness="claude_code",
    )
    return closed_cli_environment("claude_code", parent=source, recipe=recipe)


def test_build_cli_args_preserves_native_system_prompt_and_binds_ids(tmp_path: Path) -> None:
    config = BridgeConfig(
        cwd=tmp_path,
        model="claude-opus-5-5",
        reasoning_effort="low",
        tools=("Read", "Bash"),
        permission_mode="plan",
    )
    args = build_cli_args(config, cli_path="/opt/claude/bin/claude", resume="-dash-id")

    assert args == (
        "/opt/claude/bin/claude",
        "--output-format",
        "stream-json",
        "--verbose",
        "--tools",
        "Read,Bash",
        "--model",
        "claude-opus-5-5",
        "--permission-mode",
        "plan",
        "--resume=-dash-id",
        "--include-partial-messages",
        "--replay-user-messages",
        "--thinking",
        "adaptive",
        "--thinking-display",
        "summarized",
        "--effort",
        "low",
        "--input-format",
        "stream-json",
    )


def test_build_cli_args_supports_append_session_id_empty_tools_and_mcp(tmp_path: Path) -> None:
    config = BridgeConfig(
        cwd=tmp_path,
        new_session_id="00000000-0000-4000-8000-000000000001",
        system_prompt_append="Extra host note",
        tools=(),
        allowed_tools=("Read",),
        local_mcp=LocalMcpTools(
            name="local",
            command=Path("/usr/bin/mcp"),
            arguments=("--serve",),
            environment=(("TOKEN", "abc"),),
            allowed=("ping",),
        ),
    )
    args = build_cli_args(config, cli_path="/bin/claude")

    assert "--system-prompt" not in args
    assert args[args.index("--append-system-prompt") + 1] == "Extra host note"
    assert args[args.index("--tools") + 1] == ""
    assert "--session-id=00000000-0000-4000-8000-000000000001" in args
    assert args[args.index("--allowedTools") + 1] == "Read,mcp__local__ping"
    raw_mcp = args[args.index("--mcp-config") + 1]
    assert json.loads(raw_mcp) == {
        "mcpServers": {
            "local": {
                "type": "stdio",
                "command": "/usr/bin/mcp",
                "args": ["--serve"],
                "env": {"TOKEN": "abc"},
            }
        }
    }


def test_build_cli_args_rejects_both_new_session_id_and_resume(tmp_path: Path) -> None:
    config = BridgeConfig(cwd=tmp_path, new_session_id="fresh-1")
    with pytest.raises(ValueError, match="new_session_id and resume"):
        _ = build_cli_args(config, cli_path="/bin/claude", resume="old-1")


def test_build_child_env_preserves_closed_env_and_drops_sdk_version(tmp_path: Path) -> None:
    env = build_child_env(_closed(), cwd=tmp_path)

    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_WORKSPACE_ID",
        "OPENAI_API_KEY",
        "CODEX_HOME",
        "MEIVA_CLUSTER_SECRET",
        "SOME_UNLISTED_KNOB",
    ):
        assert env[name] == ""
    assert env["HOME"] == str(_USER_HOME)
    assert env["CLAUDE_CONFIG_DIR"] == str(_USER_HOME / ".claude")
    assert env["HTTPS_PROXY"] == HOSTILE_PARENT["HTTPS_PROXY"]
    assert env["XDG_CONFIG_HOME"] == HOSTILE_PARENT["XDG_CONFIG_HOME"]
    assert env["CLAUDE_CODE_ENTRYPOINT"] == "sdk-py"
    assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "0"
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert env["PWD"] == str(tmp_path)
    assert "CLAUDE_AGENT_SDK_VERSION" not in env
