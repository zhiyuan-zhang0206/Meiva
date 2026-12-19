from __future__ import annotations

from base.lm.harness.codex.auth import SECRET_ENV_NAMES, build_env

SAMPLE_KEY = "sk-proj-sample-value"


def test_the_key_never_reaches_the_child_by_default() -> None:
    env = build_env({"OPENAI_API_KEY": SAMPLE_KEY, "PATH": "/bin", "CODEX_HOME": "/h"})
    assert "OPENAI_API_KEY" not in env
    assert env["PATH"] == "/bin", "the rest of the caller's environment view rides along"
    assert "CODEX_HOME" not in env


def test_every_credential_variable_the_cli_reads_is_covered() -> None:
    env = build_env(dict.fromkeys(SECRET_ENV_NAMES, SAMPLE_KEY))
    assert env == {}
