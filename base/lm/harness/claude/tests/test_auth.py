from __future__ import annotations

from pathlib import Path

import pytest

from base.lm.harness.claude.auth import (
    AuthConfig,
    AuthMode,
    MissingApiKeyError,
    build_env,
)

SAMPLE_KEY = "sk-ant-sample-value"


SAMPLE_TOKEN = "sk-ant-oat01-sample-subscription-token"  # noqa: S105 — test fixture, not a real credential


def test_oauth_blanks_every_credential_variable() -> None:
    env = build_env(
        {
            "ANTHROPIC_API_KEY": SAMPLE_KEY,
            "ANTHROPIC_AUTH_TOKEN": "bearer",
            "CLAUDE_CODE_OAUTH_TOKEN": "tok",
            "PATH": "/bin",
        },
        AuthConfig(),
        host={},
    )
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["ANTHROPIC_AUTH_TOKEN"] == ""
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert env["PATH"] == "/bin", "the caller's environment view still rides along"


# meiva:link base/lm/harness/claude/docs/claude.md
def test_oauth_hands_the_configured_subscription_token_and_no_billing_key() -> None:
    env = build_env(
        {"PATH": "/bin"},
        AuthConfig(),
        host={
            "CLAUDE_CODE_OAUTH_TOKEN": SAMPLE_TOKEN,
            "ANTHROPIC_API_KEY": SAMPLE_KEY,
            "ANTHROPIC_AUTH_TOKEN": "bearer",
        },
    )
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SAMPLE_TOKEN
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["ANTHROPIC_AUTH_TOKEN"] == ""


# meiva:note
# The bridge hands each session a registration handle; a tool the CLI spawns needs it
# to attach as the agent it belongs to. A live turn found it dropped here, so its own
# Bash could not say which agent it was.
# meiva:link base/lm/harness/claude/docs/claude.md
def test_the_registration_handle_reaches_the_cli() -> None:
    env = build_env(
        {
            "MEIVA_HARNESS_HANDLE": "handle-1",
            "MEIVA_HOME": "/home",
            "MEIVA_PYTHON": "/opt/meiva/base/host/env/harness/meiva_python.sh",
            "MEIVA_PYTHON_EXECUTABLE": "/opt/meiva/.venv/bin/python",
        },
        AuthConfig(),
        host={},
    )
    assert env["MEIVA_HARNESS_HANDLE"] == "handle-1"
    assert env["MEIVA_HOME"] == "/home"
    assert env["MEIVA_PYTHON"].endswith("/meiva_python.sh")
    assert env["MEIVA_PYTHON_EXECUTABLE"] == "/opt/meiva/.venv/bin/python"


def test_the_zero_trace_git_remotes_setting_reaches_the_cli() -> None:
    env = build_env(
        {"MEIVA_ZERO_TRACE_GIT_REMOTES": "example-corp/", "UNRELATED_HOST_KEY": "x"},
        AuthConfig(),
        host={"UNRELATED_HOST_KEY": "x"},
    )
    assert env["MEIVA_ZERO_TRACE_GIT_REMOTES"] == "example-corp/"
    assert env["UNRELATED_HOST_KEY"] == ""


def test_api_key_mode_passes_exactly_one_secret() -> None:
    env = build_env(
        {"CLAUDE_CODE_OAUTH_TOKEN": "tok"},
        AuthConfig(mode=AuthMode.API_KEY),
        host={"ANTHROPIC_API_KEY": SAMPLE_KEY, "CLAUDE_CODE_OAUTH_TOKEN": SAMPLE_TOKEN},
    )
    assert env["ANTHROPIC_API_KEY"] == SAMPLE_KEY
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""


def test_api_key_mode_without_a_key_fails_fast() -> None:
    with pytest.raises(MissingApiKeyError):
        build_env({}, AuthConfig(mode=AuthMode.API_KEY), host={})


def test_config_dir_is_forwarded_only_when_asked() -> None:
    assert "CLAUDE_CONFIG_DIR" not in build_env({}, AuthConfig(), host={})
    env = build_env({}, AuthConfig(config_dir=Path("/workspace/claude-config")), host={})
    assert env["CLAUDE_CONFIG_DIR"] == "/workspace/claude-config"


# meiva:note
# The SDK spawns the CLI with the parent environment under the mapping we hand it, so a
# key we merely omit comes straight back. The host's own model keys are blanked by name
# instead: on 2026-10-21 a claude session's Bash tool could read the host's
# OPENAI_API_KEY because that variable was in the supervisor's environment (#5512).
# meiva:link base/lm/harness/claude/docs/claude.md
def test_a_host_credential_never_reaches_the_session() -> None:
    env = build_env(
        {},
        AuthConfig(),
        host={"OPENAI_API_KEY": "sk-host-model-key", "GEMINI_API_KEY": "gm-host-model-key"},
    )
    assert env["OPENAI_API_KEY"] == ""
    assert env["GEMINI_API_KEY"] == ""
    assert "sk-host-model-key" not in env.values()


def test_only_allowlisted_keys_carry_a_value() -> None:
    env = build_env(
        {"HOME": "/home/zzy", "SOME_UNLISTED_KNOB": "value", "MEIVA_HARNESS_HANDLE": "h-1"},
        AuthConfig(),
        host={"MEIVA_AGENT_ID": "7007", "SOME_UNLISTED_KNOB": "value"},
    )
    assert env["HOME"] == "/home/zzy"
    assert env["MEIVA_HARNESS_HANDLE"] == "h-1"
    assert env["MEIVA_AGENT_ID"] == ""
    assert env["SOME_UNLISTED_KNOB"] == ""


def test_the_session_path_wins_over_the_host_path() -> None:
    env = build_env(
        {"PATH": "/opt/harness/bin:/usr/bin:/bin"}, AuthConfig(), host={"PATH": "/usr/bin:/bin"}
    )
    assert env["PATH"] == "/opt/harness/bin:/usr/bin:/bin"


# meiva:note
# The guard is asserted on the value plane, not only on the names: the transport spawns the
# CLI with `{**os.environ, **options.env}`, so any host secret that survives under *some*
# key reaches the session even when nobody listed that name. Composing the spawn the way the
# transport does and scanning every value is the assertion that still holds when a future
# allowlist entry starts carrying one (#5512, acceptance reworded by 405 on 2026-10-22: the
# three provider keys stay present with an empty value — not ABSENT — and "empty" is what
# makes them unusable).
# meiva:link base/lm/harness/claude/docs/claude.md
def test_no_spawned_value_carries_a_host_secret() -> None:
    secrets = ("sk-host-openai-value", "host-codex-value", "sk-ant-host-value")
    host = {
        "OPENAI_API_KEY": secrets[0],
        "CODEX_API_KEY": secrets[1],
        "ANTHROPIC_API_KEY": secrets[2],
        "SOME_UNLISTED_KNOB": f"wrapped-{secrets[0]}",
        "PATH": "/usr/bin:/bin",
    }
    env = build_env({"HOME": "/home/zzy"}, AuthConfig(), host=host)
    spawned = {**host, **env}
    leaked = {
        key: value
        for key, value in spawned.items()
        if value and any(secret in value for secret in secrets)
    }
    assert leaked == {}
