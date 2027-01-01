from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.host.boundary.untyped import object_of
from base.lm.harness.claude.config import BridgeConfig
from base.lm.harness.claude.options import build_child_env, build_cli_args
from base.lm.harness.session.mcp_server import StdioMcpServer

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
_USER_HOME = Path("/home/fixture")
_HOST_HOME = Path("/home/fixture/.meiva/host")
_MEIVA_HOME = Path("/home/fixture/.meiva")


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
    return closed_cli_environment("claude_code", recipe=recipe)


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
        "--no-chrome",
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


@pytest.mark.parametrize("resume", [None, "existing-session"])
def test_denied_mcp_urls_apply_to_new_and_resumed_sessions(
    tmp_path: Path, resume: str | None
) -> None:
    endpoint = "http://localhost:8280/mcp/local"
    config = BridgeConfig(
        cwd=tmp_path,
        mcp_servers=(StdioMcpServer("chrome", Path("/usr/bin/mcp")),),
        denied_mcp_urls=(endpoint,),
    )
    args = build_cli_args(config, cli_path="/bin/claude", resume=resume)
    assert json.loads(args[args.index("--settings") + 1]) == {
        "deniedMcpServers": [{"serverUrl": endpoint}, {"serverUrl": endpoint + "/"}],
    }
    assert object_of(json.loads, args[args.index("--mcp-config") + 1]) == {
        "mcpServers": {
            "chrome": {
                "type": "stdio",
                "command": "/usr/bin/mcp",
                "args": [],
                "env": {},
            }
        },
    }
    assert "--strict-mcp-config" not in args
    assert "--setting-sources" not in args


def test_build_cli_args_supports_append_session_id_empty_tools_and_mcp(tmp_path: Path) -> None:
    config = BridgeConfig(
        cwd=tmp_path,
        new_session_id="00000000-0000-4000-8000-000000000001",
        system_prompt_append="Extra host note",
        tools=(),
        allowed_tools=("Read",),
        mcp_servers=(
            StdioMcpServer("local", Path("/usr/bin/mcp"), ("--serve",), (("SOCKET", "/s"),)),
        ),
    )
    args = build_cli_args(config, cli_path="/bin/claude")

    assert "--system-prompt" not in args
    assert args[args.index("--append-system-prompt") + 1] == "Extra host note"
    assert args[args.index("--tools") + 1] == ""
    assert "--session-id=00000000-0000-4000-8000-000000000001" in args
    assert args[args.index("--allowedTools") + 1] == "Read"
    raw_mcp = args[args.index("--mcp-config") + 1]
    assert json.loads(raw_mcp) == {
        "mcpServers": {
            "local": {
                "type": "stdio",
                "command": "/usr/bin/mcp",
                "args": ["--serve"],
                "env": {"SOCKET": "/s"},
            }
        }
    }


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
        "CLAUDE_CONFIG_DIR",
        "SOME_UNLISTED_KNOB",
    ):
        assert name not in env
    assert env["HOME"] == str(_USER_HOME)
    assert env["HTTPS_PROXY"] == HOSTILE_PARENT["HTTPS_PROXY"]
    assert env["XDG_CONFIG_HOME"] == HOSTILE_PARENT["XDG_CONFIG_HOME"]
    assert env["CLAUDE_CODE_ENTRYPOINT"] == "sdk-py"
    assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "0"
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert env["CLAUDE_CODE_SILENT_TURN_REMINDER"] == "0"
    assert env["PWD"] == str(tmp_path)
    assert "CLAUDE_AGENT_SDK_VERSION" not in env


def test_build_cli_args_passes_optional_21358_flags(tmp_path: Path) -> None:
    default_args = build_cli_args(BridgeConfig(cwd=tmp_path), cli_path="/bin/claude")
    assert "--exclude-dynamic-system-prompt-sections" not in default_args
    assert "--autocompact" not in default_args
    assert "--fallback-model" not in default_args

    config = BridgeConfig(
        cwd=tmp_path,
        model="claude-sonnet-5-6",
        exclude_dynamic_system_prompt_sections=True,
        autocompact_tokens=100_000,
        fallback_model="claude-opus-5-6,claude-haiku-5-5",
    )
    args = build_cli_args(config, cli_path="/bin/claude")
    assert "--exclude-dynamic-system-prompt-sections" in args
    assert args[args.index("--autocompact") + 1] == "100000"
    assert args[args.index("--fallback-model") + 1] == "claude-opus-5-6,claude-haiku-5-5"

    # CLI accepts fallback_model equal to model without error.
    same = BridgeConfig(cwd=tmp_path, model="claude-sonnet-5-6", fallback_model="claude-sonnet-5-6")
    same_args = build_cli_args(same, cli_path="/bin/claude")
    assert same_args[same_args.index("--fallback-model") + 1] == "claude-sonnet-5-6"


@pytest.mark.parametrize("bad_tokens", [99_999, 50_000, 0, -1, True, False])
def test_bridge_config_rejects_invalid_autocompact_tokens(tmp_path: Path, bad_tokens: int) -> None:
    with pytest.raises(ValueError, match="autocompact_tokens must be an integer >= 100000"):
        _ = BridgeConfig(cwd=tmp_path, autocompact_tokens=bad_tokens)


@pytest.mark.parametrize(
    "bad_fallback", ["", "   ", "claude-opus-5-6,", ",claude-opus-5-6", "a, ,b"]
)
def test_bridge_config_rejects_blank_fallback_model_entries(
    tmp_path: Path, bad_fallback: str
) -> None:
    with pytest.raises(ValueError, match="fallback_model must be a non-empty"):
        _ = BridgeConfig(cwd=tmp_path, fallback_model=bad_fallback)


def test_build_cli_args_supports_fork_session_with_new_session_id(tmp_path: Path) -> None:
    src = "11111111-1111-7111-8111-111111111111"
    child = "22222222-2222-7222-8222-222222222222"
    config = BridgeConfig(cwd=tmp_path, new_session_id=child, fork_session=True)
    args = build_cli_args(config, cli_path="/bin/claude", resume=src)
    resume_idx = args.index(f"--resume={src}")
    assert args[resume_idx + 1] == "--fork-session"
    assert f"--session-id={child}" in args


def test_build_cli_args_rejects_fork_without_resume_and_conflicting_non_fork_ids(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="fork_session requires resume"):
        _ = build_cli_args(BridgeConfig(cwd=tmp_path, fork_session=True), cli_path="/bin/claude")
    with pytest.raises(ValueError, match="cannot set both new_session_id and resume"):
        _ = build_cli_args(
            BridgeConfig(cwd=tmp_path, new_session_id="child-id"),
            cli_path="/bin/claude",
            resume="src-id",
        )
