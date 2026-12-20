import logging
import plistlib
from pathlib import Path
from stat import S_IMODE

import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from base.host.system.launchd import LAUNCHD_PLIST_MODE
from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    wait_for_antigravity_server,
)
from meiva_meta_harness.external_bridge.cli import (
    BridgeCliContext,
    build_parser,
    make_token_provider,
    run_cli,
)

_OBJ = TypeAdapter(dict[str, object])
_CASCADE = "fixture-cascade"
_BINDING = "a" * 32
_AGENT = "fixture-agent"


async def test_closed_app_waits_at_the_legacy_cadence_until_it_reopens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reopened = AntigravityServer("127.0.0.1:4102", "fixture-reopened")
    sleeps: list[float] = []

    async def discover() -> AntigravityServer:
        if len(sleeps) < 2:
            raise RuntimeError("No app in fixture")
        return reopened

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    caplog.set_level(logging.INFO)
    assert await wait_for_antigravity_server(discover, sleep=sleep) == reopened
    assert sleeps == [30, 30]
    assert sum("waiting for the Antigravity app" in row.message for row in caplog.records) == 1


def test_installed_bridge_unit_uses_an_independent_python_and_state_dir(tmp_path: Path) -> None:
    python = tmp_path / "independent" / ".venv" / "bin" / "python"
    options = BridgeCliContext(
        environ={"MEIVA_NODE_HOME": "/unused/host", "MEIVA_HOME": "/unused/meiva", "LANG": "C"},
        home_dir=tmp_path,
        python_executable=python,
        darwin=True,
        uid=501,
    )
    agent = "0190a000-0000-7000-8000-000000000001"
    bearer, pairing, state = (tmp_path / name for name in ("bearer", "pairing", "sender"))
    bridge_args = [
        "--bridge-url",
        "https://mcp.example.test/bridge/v1",
        "--token-file",
        str(bearer),
        "--agent-uuid",
        agent,
        "--binding-id",
        _BINDING,
        "--generation",
        "1",
        "--pairing-file",
        str(pairing),
        "--session-id",
        _CASCADE,
        "--state-dir",
        str(state),
    ]

    assert run_cli([*bridge_args, "--install-launchd", "18"], ctx=options) == 0
    label = "io.meiva.bridge.antigravity.18"
    agents_dir = tmp_path / "Library" / "LaunchAgents"
    plist = agents_dir / f"{label}.plist"
    payload = _OBJ.validate_python(object_of(plistlib.loads, plist.read_bytes()))
    program = TypeAdapter(list[str]).validate_python(payload["ProgramArguments"])
    assert program[:8] == [
        str(python),
        "-I",
        "-B",
        "-u",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.external_bridge",
    ]
    assert program[8:] == bridge_args
    assert object_of(getattr, build_parser().parse_args(program[8:]), "agent_uuid") == agent
    assert payload["WorkingDirectory"] == str(state)
    assert S_IMODE(plist.stat().st_mode) == LAUNCHD_PLIST_MODE
    assert (payload["KeepAlive"], payload["RunAtLoad"], payload["ThrottleInterval"]) == (
        True,
        True,
        5,
    )
    environment = TypeAdapter(dict[str, str]).validate_python(payload["EnvironmentVariables"])
    assert environment == {"HOME": str(tmp_path.resolve()), "LANG": "C"}
    assert (state / "logs").is_dir()
    with pytest.raises(ValueError, match="Invalid bridge label suffix"):
        _ = run_cli([*bridge_args, "--install-launchd", "../outside"], ctx=options)


def test_bridge_credential_has_an_explicit_file(tmp_path: Path) -> None:
    token_file = tmp_path / "daemon-bearer"
    _ = token_file.write_text("")
    with pytest.raises(ValueError, match="Daemon bearer file is empty"):
        _ = make_token_provider(token_file)
    _ = token_file.write_text("initial")
    read = make_token_provider(token_file)
    _ = token_file.write_text("changed")
    assert read() == "changed"
