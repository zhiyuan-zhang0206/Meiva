import plistlib
from pathlib import Path
from stat import S_IMODE

import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from base.host.system.launchd import LAUNCHD_PLIST_MODE
from meiva_meta_harness.external_bridge.cli import BridgeCliContext, build_parser, run_cli

_OBJ = TypeAdapter(dict[str, object])
_STR_LIST = TypeAdapter(list[str])
_STR_DICT = TypeAdapter(dict[str, str])


def _base_argv(tmp_path: Path) -> list[str]:
    return [
        "codex-desktop",
        "--bridge-url",
        "https://bridge.example.test/bridge/v1",
        "--agent-uuid",
        "0190a000-0000-7000-8000-000000000001",
        "--binding-id",
        "a" * 32,
        "--generation",
        "1",
        "--token-file",
        str(tmp_path / "bearer"),
        "--pairing-file",
        str(tmp_path / "pairing"),
        "--state-dir",
        str(tmp_path / "state"),
    ]


def test_codex_cli_requires_a_thread_and_absolute_socket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    context = BridgeCliContext({}, tmp_path, tmp_path / "python", darwin=False, uid=501)
    argv = _base_argv(tmp_path)
    with pytest.raises(SystemExit) as missing:
        _ = run_cli(argv, ctx=context)
    assert missing.value.code == 2
    assert "--thread-id" in capsys.readouterr().err
    with pytest.raises(ValueError, match="daemon socket path must be absolute"):
        _ = run_cli(
            [*argv, "--thread-id", "selected", "--daemon-socket", "relative.sock"], ctx=context
        )
    assert not (tmp_path / "state").exists()


def test_codex_install_launchd_writes_aqua_plist_with_auto_discovery(tmp_path: Path) -> None:
    python = tmp_path / "venv" / "bin" / "python"
    codex_home = tmp_path / "custom-codex"
    context = BridgeCliContext(
        {"LANG": "C", "CODEX_HOME": str(codex_home), "MEIVA_HOME": "/unused"},
        tmp_path,
        python,
        darwin=True,
        uid=501,
    )
    argv = [*_base_argv(tmp_path), "--thread-id", "thread-19"]
    assert run_cli([*argv, "--install-launchd", "19"], ctx=context) == 0

    label = "meiva.bridge.codex.19"
    plist = tmp_path / "Library" / "LaunchAgents" / f"{label}.plist"
    payload = _OBJ.validate_python(object_of(plistlib.loads, plist.read_bytes()))
    assert payload["Label"] == label
    assert payload["LimitLoadToSessionType"] == "Aqua"
    assert (
        payload["KeepAlive"],
        payload["RunAtLoad"],
        payload["ThrottleInterval"],
        payload["ExitTimeOut"],
    ) == (True, True, 5, 30)
    assert S_IMODE(plist.stat().st_mode) == LAUNCHD_PLIST_MODE
    program = _STR_LIST.validate_python(payload["ProgramArguments"])
    assert program[:9] == [
        str(python),
        "-I",
        "-B",
        "-u",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.external_bridge",
        "codex-desktop",
    ]
    assert "--daemon-socket" not in program
    parsed = build_parser(desktop=True).parse_args(program[9:])
    assert object_of(getattr, parsed, "thread_id") == "thread-19"
    assert object_of(getattr, parsed, "daemon_socket") is None
    env = _STR_DICT.validate_python(payload["EnvironmentVariables"])
    assert env == {"HOME": str(tmp_path.resolve()), "LANG": "C", "CODEX_HOME": str(codex_home)}

    pinned = tmp_path / "custom.sock"
    assert (
        run_cli([*argv, "--daemon-socket", str(pinned), "--install-launchd", "20"], ctx=context)
        == 0
    )
    pinned_payload = _OBJ.validate_python(
        object_of(
            plistlib.loads,
            (tmp_path / "Library" / "LaunchAgents" / "meiva.bridge.codex.20.plist").read_bytes(),
        )
    )
    pinned_program = _STR_LIST.validate_python(pinned_payload["ProgramArguments"])
    assert "--daemon-socket" in pinned_program
    assert str(pinned.resolve()) in pinned_program

    with pytest.raises(ValueError, match="Invalid bridge label suffix"):
        _ = run_cli([*argv, "--install-launchd", "../escape"], ctx=context)
    with pytest.raises(ValueError, match="daemon socket path must be absolute"):
        _ = run_cli([*argv, "--daemon-socket", "rel.sock", "--install-launchd", "21"], ctx=context)
