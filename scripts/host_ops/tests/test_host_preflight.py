"""Prepare's `host preflight`: the staged release derives the host plist and checks Claude's login."""

from __future__ import annotations

import json
import plistlib
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.plist import claude_login_refusal, plan_installed_host
from services.agent_runner.host_deploy import LocalDeployConfig

_HOST = "io.meiva.host.mini"
_OBJ = TypeAdapter(dict[str, object])
_STR = TypeAdapter(dict[str, str])
_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)


def _deploy() -> LocalDeployConfig:
    return LocalDeployConfig(
        python_bin=Path("/opt/deploy/python3"),
        uv_bin=Path("/opt/uv/bin/uv"),
        host_label=_HOST,
        extra_path="/deploy/bin:/usr/bin",
    )


def test_the_derived_host_plist_keeps_the_installed_unit_but_not_the_oauth_token(
    tmp_path: Path,
) -> None:
    home, user_home = tmp_path / "host", tmp_path / "user"
    plist_path = f"{user_home}/Library/LaunchAgents/{_HOST}.plist"
    args = [
        "/opt/toolchain/bin/interpreter",
        f"{home}/bin/node_entry.py",
        "--home",
        str(home),
        "--config",
        f"{home}/host.json",
        "--browser-port",
        "8280",
        "--live-chat-labels-file",
        "gone.json",
    ]
    env = {"PATH": "/installed/bin:/usr/bin", "CLAUDE_CODE_OAUTH_TOKEN": "t", "KEEP": "1"}
    raw = plistlib.dumps({"Label": _HOST, "ProgramArguments": args, "EnvironmentVariables": env})
    plan = plan_installed_host(
        home,
        user_home,
        _deploy(),
        read=lambda path: raw if path == plist_path else None,
        run=lambda _script: (1, b""),
    )
    assert plan.error is None and plan.rendered is not None
    assert plan.dropped == ("--live-chat-labels-file", "gone.json")
    derived = _OBJ.validate_python(plistlib.loads(plan.rendered))
    derived_args = TypeAdapter(list[str]).validate_python(derived["ProgramArguments"])
    assert derived_args == args[:8]
    derived_env = _STR.validate_python(derived["EnvironmentVariables"])
    assert derived_env["PATH"] == env["PATH"] and derived_env["KEEP"] == "1"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in derived_env
    missing = plan_installed_host(home, user_home, _deploy(), read=lambda _p: None)
    assert missing.error is not None and "no host plist" in missing.error


def test_a_host_claude_without_a_login_refuses_prepare_with_the_operator_instruction() -> None:
    seen: list[dict[str, str]] = []

    def answer(logged_in: bool):
        def runner(args: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            seen.append(_STR.validate_python(kw["env"]))
            out = json.dumps({"loggedIn": logged_in, "authMethod": "claude.ai"})
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

        return runner

    environment = {"HOME": "/Users/u", "PATH": "/usr/bin:/bin", "USER": "u"}
    claude = Path("/opt/claude")
    assert claude_login_refusal("mini", claude, environment, now=_NOW, runner=answer(True)) is None
    refusal = claude_login_refusal("mini", claude, environment, now=_NOW, runner=answer(False))
    assert refusal is not None
    assert refusal.startswith("the user must run `claude` once in mini's GUI Terminal")
    assert seen[0]["HOME"] == "/Users/u" and seen[0]["USER"] == "u"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen[0]
    assert claude_login_refusal("mini", None, environment, now=_NOW) is not None
