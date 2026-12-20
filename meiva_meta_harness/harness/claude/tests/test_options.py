from __future__ import annotations

from pathlib import Path

import pytest

from meiva_meta_harness.harness.claude.config import BridgeConfig
from meiva_meta_harness.harness.claude.options import option_values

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


def test_selected_effort_reaches_the_claude_sdk(tmp_path: Path) -> None:
    config = BridgeConfig(cwd=tmp_path, model="claude-opus-5-5", reasoning_effort="low")
    values = option_values(
        config,
        environ={},
        cli_path=None,
        option_fields=("extra_args", "thinking", "effort", "system_prompt"),
        resume="previous",
    )
    assert values["model"] == "claude-opus-5-5"
    assert values["effort"] == "low"
    assert values["resume"] == "previous"
    with pytest.raises(ValueError, match="does not support the selected effort"):
        option_values(
            config,
            environ={},
            cli_path=None,
            option_fields=(
                "extra_args",
                "system_prompt",
            ),
            resume=None,
        )


def test_the_values_are_the_boundary_the_cli_runs_under(tmp_path: Path) -> None:
    config = BridgeConfig(
        cwd=tmp_path, model="model-x", tools=("Read", "Bash"), permission_mode="plan"
    )

    values = option_values(
        config,
        environ=_closed(),
        cli_path="/opt/claude/bin/claude",
        option_fields=("extra_args", "thinking", "model", "system_prompt"),
        resume="sess-9",
    )

    assert values["cli_path"] == "/opt/claude/bin/claude"
    assert values["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert values["model"] == "model-x"
    assert values["cwd"] == str(tmp_path)
    assert values["tools"] == ["Read", "Bash"]
    assert values["permission_mode"] == "plan"
    assert "max_turns" not in values
    assert "setting_sources" not in values
    assert "strict_mcp_config" not in values
    assert values["include_partial_messages"] is True
    assert values["resume"] == "sess-9"
    assert values["system_prompt"] == {"type": "preset", "preset": "claude_code"}
    assert "forward_subagent_text" not in values


def test_the_child_environment_is_the_closed_cli_environment(tmp_path: Path) -> None:
    values = option_values(
        BridgeConfig(cwd=tmp_path),
        environ=_closed(),
        cli_path=None,
        option_fields=(
            "extra_args",
            "system_prompt",
        ),
        resume=None,
    )

    env = values["env"]
    assert isinstance(env, dict)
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
    assert env["HTTPS_PROXY"] == HOSTILE_PARENT["HTTPS_PROXY"]
    assert env["XDG_CONFIG_HOME"] == HOSTILE_PARENT["XDG_CONFIG_HOME"]
    assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "0"
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    spawned: dict[str, str] = {**HOSTILE_PARENT, **env}
    assert not any(
        secret in value
        for secret in (
            "must-not-ride",
            "must-not-ride-either",
            "must-not-ride-auth",
            "must-not-ride-token",
            "must-not-ride-cluster-secret",
        )
        for key, value in spawned.items()
        if key != "PATH"
    )
    assert spawned["HOME"] == str(_USER_HOME)
    assert spawned["CLAUDE_CONFIG_DIR"] == str(_USER_HOME / ".claude")
    assert spawned["ANTHROPIC_API_KEY"] == ""


def test_the_session_delivery_and_tool_facts_reach_the_cli(tmp_path: Path) -> None:
    facts = {
        "MEIVA_HOST_SDK_SOCKET": "/run/meiva/sdk.sock",
        "MEIVA_PYTHON": "/opt/meiva/base/host/env/harness/meiva_python.sh",
        "MEIVA_PYTHON_EXECUTABLE": "/opt/meiva/.venv/bin/python",
    }
    env = _closed(facts=facts)
    values = option_values(
        BridgeConfig(cwd=tmp_path),
        environ=env,
        cli_path=None,
        option_fields=("extra_args", "system_prompt"),
        resume=None,
    )
    child = values["env"]
    assert isinstance(child, dict)
    assert isinstance(child["MEIVA_PYTHON"], str)
    assert child["MEIVA_HOST_SDK_SOCKET"] == "/run/meiva/sdk.sock"
    assert child["MEIVA_HOME"] == str(_MEIVA_HOME)
    assert child["MEIVA_NODE_HOME"] == str(_HOST_HOME)
    assert child["MEIVA_PYTHON"].endswith("/meiva_python.sh")
    assert child["MEIVA_PYTHON_EXECUTABLE"] == "/opt/meiva/.venv/bin/python"


def test_no_spawned_value_carries_a_host_secret(tmp_path: Path) -> None:
    env = _closed()
    values = option_values(
        BridgeConfig(cwd=tmp_path),
        environ=env,
        cli_path=None,
        option_fields=("extra_args", "system_prompt"),
        resume=None,
    )
    child = values["env"]
    assert isinstance(child, dict)
    spawned: dict[str, str] = {**HOSTILE_PARENT, **child}
    leaked = {
        key: value
        for key, value in spawned.items()
        if value
        and any(
            secret in value
            for secret in (
                "must-not-ride",
                "must-not-ride-either",
                "must-not-ride-token",
                "must-not-ride-cluster-secret",
            )
        )
    }
    assert leaked == {}


def test_the_two_conditional_options_ride_only_when_they_are_supported(tmp_path: Path) -> None:
    without = option_values(
        BridgeConfig(cwd=tmp_path),
        environ={},
        cli_path=None,
        option_fields=("extra_args", "model", "system_prompt"),
        resume=None,
    )
    with_field = option_values(
        BridgeConfig(cwd=tmp_path),
        environ={},
        cli_path=None,
        option_fields=("extra_args", "thinking", "system_prompt"),
        resume=None,
    )

    assert "cli_path" not in without
    assert "thinking" not in without
    assert with_field["thinking"] == {"type": "adaptive", "display": "summarized"}


def test_an_unset_tool_list_stays_unset_and_a_set_one_is_a_list(tmp_path: Path) -> None:
    unset = option_values(
        BridgeConfig(cwd=tmp_path),
        environ={},
        cli_path=None,
        option_fields=(
            "extra_args",
            "system_prompt",
        ),
        resume=None,
    )
    listed = option_values(
        BridgeConfig(cwd=tmp_path, tools=("Read",)),
        environ={},
        cli_path=None,
        option_fields=(
            "extra_args",
            "system_prompt",
        ),
        resume=None,
    )

    assert unset["tools"] is None
    assert listed["tools"] == ["Read"]


def test_an_sdk_without_the_system_prompt_option_fails_instead_of_running_on_the_stub(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="does not support the system prompt preset"):
        option_values(
            BridgeConfig(cwd=tmp_path),
            environ={},
            cli_path=None,
            option_fields=("extra_args", "thinking", "model"),
            resume=None,
        )


def test_an_sdk_that_cannot_pass_replay_user_messages_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="replay-user-messages"):
        _ = option_values(
            BridgeConfig(cwd=tmp_path),
            environ={},
            cli_path=None,
            option_fields=("system_prompt",),
            resume=None,
        )


def test_every_session_asks_the_cli_to_echo_user_messages(tmp_path: Path) -> None:
    values = option_values(
        BridgeConfig(cwd=tmp_path),
        environ={},
        cli_path=None,
        option_fields=("extra_args", "system_prompt"),
        resume=None,
    )
    assert values["extra_args"] == {"replay-user-messages": None}
