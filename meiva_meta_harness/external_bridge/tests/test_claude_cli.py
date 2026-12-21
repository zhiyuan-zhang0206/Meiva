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
        "claude-code",
        "--bridge-url",
        "https://bridge.example.test/bridge/v1",
        "--agent-uuid",
        "0190a000-0000-7000-8000-000000000002",
        "--binding-id",
        "b" * 32,
        "--generation",
        "1",
        "--token-file",
        str(tmp_path / "bearer"),
        "--pairing-file",
        str(tmp_path / "pairing"),
        "--state-dir",
        str(tmp_path / "state"),
    ]


def test_claude_cli_requires_session_id_and_validates_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    context = BridgeCliContext({}, tmp_path, tmp_path / "python", darwin=False, uid=501)
    argv = _base_argv(tmp_path)
    with pytest.raises(SystemExit) as missing:
        _ = run_cli(argv, ctx=context)
    assert missing.value.code == 2
    assert "--session-id" in capsys.readouterr().err
    with pytest.raises(ValueError, match="Invalid Claude Code session ID"):
        _ = run_cli([*argv, "--session-id", "../escape", "--install-launchd", "1"], ctx=context)
    with pytest.raises(ValueError, match="Unknown Claude reasoning effort"):
        _ = run_cli(
            [*argv, "--session-id", "sess-1", "--effort", "turbo", "--install-launchd", "1"],
            ctx=context,
        )
    assert not (tmp_path / "state").exists()


def _read_plist_payload(plist: Path) -> dict[str, object]:
    return _OBJ.validate_python(object_of(plistlib.loads, plist.read_bytes()))


def _claude_context(tmp_path: Path, config_dir: Path) -> BridgeCliContext:
    return BridgeCliContext(
        {
            "LANG": "C",
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "PATH": "/usr/local/bin:/usr/bin",
            "MEIVA_HOME": "/unused",
        },
        tmp_path,
        tmp_path / "venv" / "bin" / "python",
        darwin=True,
        uid=501,
    )


def test_claude_install_launchd_writes_aqua_plist(tmp_path: Path) -> None:
    config_dir = tmp_path / "custom-claude"
    context = _claude_context(tmp_path, config_dir)
    argv = [*_base_argv(tmp_path), "--session-id", "0190a000-0000-41cc-8c1f-c0f70536544d"]
    assert run_cli([*argv, "--install-launchd", "21"], ctx=context) == 0

    label = "meiva.bridge.claude.21"
    plist = tmp_path / "Library" / "LaunchAgents" / f"{label}.plist"
    payload = _read_plist_payload(plist)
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
        str(tmp_path / "venv" / "bin" / "python"),
        "-I",
        "-B",
        "-u",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.external_bridge",
        "claude-code",
    ]
    parsed = build_parser(claude=True).parse_args(program[9:])
    assert object_of(getattr, parsed, "session_id") == "0190a000-0000-41cc-8c1f-c0f70536544d"
    assert _STR_DICT.validate_python(payload["EnvironmentVariables"]) == {
        "HOME": str(tmp_path.resolve()),
        "LANG": "C",
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "PATH": "/usr/local/bin:/usr/bin",
    }
    with pytest.raises(ValueError, match="Invalid bridge label suffix"):
        _ = run_cli([*argv, "--install-launchd", "../escape"], ctx=context)


def test_claude_install_launchd_forwards_overrides(tmp_path: Path) -> None:
    transcript = tmp_path / "record.jsonl"
    cwd = tmp_path / "project"
    claude_bin = tmp_path / "bin" / "claude"
    context = _claude_context(tmp_path, tmp_path / "custom-claude")
    argv = [
        *_base_argv(tmp_path),
        "--session-id",
        "0190a000-0000-41cc-8c1f-c0f70536544d",
        "--transcript-path",
        str(transcript),
        "--cwd",
        str(cwd),
        "--claude-bin",
        str(claude_bin),
        "--model",
        "claude-opus-5-5",
        "--effort",
        "xhigh",
        "--permission-mode",
        "acceptEdits",
        "--install-launchd",
        "22",
    ]
    assert run_cli(argv, ctx=context) == 0
    plist = tmp_path / "Library" / "LaunchAgents" / "meiva.bridge.claude.22.plist"
    program = _STR_LIST.validate_python(_read_plist_payload(plist)["ProgramArguments"])
    parsed = build_parser(claude=True).parse_args(program[9:])
    assert object_of(getattr, parsed, "transcript_path") == transcript.resolve()
    assert object_of(getattr, parsed, "cwd") == cwd.resolve()
    assert object_of(getattr, parsed, "claude_bin") == claude_bin.resolve()
    assert object_of(getattr, parsed, "model") == "claude-opus-5-5"
    assert object_of(getattr, parsed, "effort") == "xhigh"
    assert object_of(getattr, parsed, "permission_mode") == "acceptEdits"
