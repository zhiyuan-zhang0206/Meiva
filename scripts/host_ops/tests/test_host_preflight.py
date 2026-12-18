"""Prepare's `host preflight` derives the host plist using the staged release."""

from __future__ import annotations

import json
import plistlib
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.plist import plan_installed_host, run_host_preflight
from services.agent_runner.host_deploy import LocalDeployConfig

_HOST = "io.meiva.host.mini"
_OBJ = TypeAdapter(dict[str, object])
_STR = TypeAdapter(dict[str, str])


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


def test_host_preflight_reads_the_roster_without_loading_agent_settings(tmp_path: Path) -> None:
    config = tmp_path / "host.json"
    document = {"payload": "{}", "signature": "0" * 128}
    _ = config.write_text(
        json.dumps(
            {
                "node": "mini",
                "cluster": "c",
                "operator_key": "0" * 64,
                "genesis_digest": "0" * 64,
                "membership": [document],
                "agents": [
                    {
                        "agent": "0190a000-0000-71d2-8976-cdbfbcb7dcfd",
                        "placement": [document],
                        "workspace": str(tmp_path / "workspace"),
                        "activate": True,
                        "harness": "unknown-harness",
                        "reasoning_effort": "unknown-effort",
                        "native": {"model_credentials_from_runner": True},
                    },
                ],
                "claude_balance_source": "old-settings",
                "port": 8280,
                "local_token_file": str(tmp_path / "local-token"),
                "deploy": _deploy().model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    plist = plistlib.dumps(
        {
            "Label": _HOST,
            "ProgramArguments": [
                "/opt/toolchain/bin/interpreter",
                str(tmp_path / "bin" / "node_entry.py"),
                "--home",
                str(tmp_path),
                "--config",
                str(config),
            ],
        }
    )
    out = tmp_path / "staged.plist"
    _ = run_host_preflight(tmp_path, out, user_home=tmp_path, read=lambda _path: plist)
    assert _OBJ.validate_python(plistlib.loads(out.read_bytes()))["Label"] == _HOST

    invalid_port = config.read_text().replace('"port": 8280', '"port": 70000')
    _ = config.write_text(invalid_port, encoding="utf-8")
    with pytest.raises(ValueError, match="port"):
        _ = run_host_preflight(tmp_path, out, user_home=tmp_path, read=lambda _path: plist)
