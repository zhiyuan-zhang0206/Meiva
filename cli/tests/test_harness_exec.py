from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest

from cli.commands.harness import cmd_harness_exec, cmd_harness_verify_sessions
from cli.database.tests.command_inputs import command_runtime as command_runtime
from cli.parsers import build_parser


class RecordingAttachment:
    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0

    def __enter__(self) -> RecordingAttachment:
        self.entered += 1
        return self

    def __exit__(self, *exc_info: object) -> bool:
        self.exited += 1
        return False


def opener(attachment: RecordingAttachment, calls: list[tuple[Any, ...]]) -> Any:
    def open_attachment(handle: str | None, **kwargs: Any) -> RecordingAttachment:
        calls.append((handle, kwargs))
        return attachment

    return open_attachment


def test_exec_runs_the_file_inside_one_attachment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "ran.txt"
    script = tmp_path / "script.py"
    script.write_text(
        "import pathlib\nimport meiva\n"
        f"pathlib.Path(r'{marker}').write_text('ran')\n"
        "assert meiva is not None\n",
        encoding="utf-8",
    )
    attachment = RecordingAttachment()
    calls: list[tuple[Any, ...]] = []
    code = cmd_harness_exec(
        file=str(script),
        handle="hx_test",
        agent_id=41,
        session_id="session-1",
        opener=opener(attachment, calls),
        stdin=io.StringIO(),
    )
    assert code == 0
    assert marker.read_text(encoding="utf-8") == "ran"
    assert calls == [("hx_test", {"agent_id": 41, "session_id": "session-1"})]
    assert (attachment.entered, attachment.exited) == (1, 1)
    assert capsys.readouterr().err == ""


def test_exec_reads_stdin_when_no_file_is_given(
    capsys: pytest.CaptureFixture[str],
) -> None:
    attachment = RecordingAttachment()
    calls: list[tuple[Any, ...]] = []
    code = cmd_harness_exec(
        file="-",
        handle="hx_test",
        agent_id=None,
        session_id=None,
        opener=opener(attachment, calls),
        stdin=io.StringIO("print('from stdin')\n"),
    )
    assert code == 0
    assert capsys.readouterr().out == "from stdin\n"
    assert calls == [("hx_test", {"agent_id": None, "session_id": None})]


def test_an_empty_script_exits_one_with_a_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[Any, ...]] = []
    code = cmd_harness_exec(
        file=None,
        handle="hx_test",
        agent_id=None,
        session_id=None,
        opener=opener(RecordingAttachment(), calls),
        stdin=io.StringIO("   \n"),
    )
    assert code == 1
    assert "must be nonempty" in capsys.readouterr().err
    assert calls == []


def test_a_missing_file_exits_one_with_a_message(capsys: pytest.CaptureFixture[str]) -> None:
    code = cmd_harness_exec(
        file="/nonexistent/harness-script.py",
        handle="hx_test",
        agent_id=None,
        session_id=None,
        opener=lambda *_args, **_kwargs: RecordingAttachment(),
        stdin=io.StringIO(),
    )
    assert code == 1
    assert "harness:" in capsys.readouterr().err


def test_a_refused_attachment_exits_one(capsys: pytest.CaptureFixture[str]) -> None:
    def refuse(*args: Any, **kwargs: Any) -> RecordingAttachment:
        raise RuntimeError("this process already has an external attachment")

    code = cmd_harness_exec(
        file="-",
        stdin=io.StringIO("print('never runs')\n"),
        handle="hx_test",
        agent_id=None,
        session_id=None,
        opener=refuse,
    )
    assert code == 1
    assert "already has an external attachment" in capsys.readouterr().err


def test_revocation_during_the_script_exits_one(capsys: pytest.CaptureFixture[str]) -> None:
    attachment = RecordingAttachment()
    code = cmd_harness_exec(
        file="-",
        stdin=io.StringIO(
            "from meiva.boot import HarnessAttachError\n"
            "raise HarnessAttachError('the harness registration was retired')\n"
        ),
        handle="hx_test",
        agent_id=None,
        session_id=None,
        opener=opener(attachment, []),
    )
    assert code == 1
    assert (attachment.entered, attachment.exited) == (1, 1)
    assert capsys.readouterr().err == "harness: the harness registration was retired\n"


def test_the_parser_binds_the_harness_group() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["harness", "exec", "--file", "script.py", "--agent-id", "41", "--session-id", "s-1"]
    )
    assert args.cmd == "harness"
    assert args.harness_cmd == "exec"
    assert args.file == "script.py"
    assert args.agent_id == 41
    assert args.session_id == "s-1"
    assert args.func is not None


def test_the_parser_defaults_to_the_environment_handle() -> None:
    parser = build_parser()
    args = parser.parse_args(["harness", "exec"])
    assert args.handle is None
    assert args.file is None


def test_verify_sessions_fails_naming_a_record_left_in_the_old_layout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from base import paths

    assert cmd_harness_verify_sessions(home=tmp_path) == 0
    sessions = paths.harness_sessions_dir(home=tmp_path)
    sessions.mkdir(parents=True)
    (sessions / "7509.json").write_text("{}", encoding="utf-8")

    assert cmd_harness_verify_sessions(home=tmp_path) == 1

    err = capsys.readouterr().err
    assert "7509.json: single-slot layout" in err and "meiva converge" in err
    assert (
        build_parser().parse_args(["harness", "verify-sessions"]).harness_cmd == "verify-sessions"
    )


@pytest.mark.parametrize("handle", [None, "", "   "])
def test_missing_handle_refuses_before_opening_or_running_input(
    handle: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[Any, ...]] = []
    code = cmd_harness_exec(
        file="-",
        handle=handle,
        agent_id=41,
        session_id=None,
        opener=opener(RecordingAttachment(), calls),
        stdin=io.StringIO("raise AssertionError('must not run')"),
    )
    assert code == 1
    assert calls == []
    error = capsys.readouterr().err
    assert "MEIVA_HARNESS_HANDLE" in error
    assert "--agent-id only checks identity" in error


def test_parser_uses_the_bridge_environment_handle(
    command_runtime: object, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from cli.database.runtime import CommandRuntime, Terminal

    assert isinstance(command_runtime, CommandRuntime)
    runtime = replace(
        command_runtime,
        host=replace(command_runtime.host, environ={"MEIVA_HARNESS_HANDLE": "hx_unregistered"}),
        terminal=Terminal(
            stdin=io.StringIO("raise AssertionError('must not run')"),
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        ),
    )
    args = build_parser().parse_args(["harness", "exec"])
    args.runtime = runtime
    assert args.func(args) == 1
    assert "no harness session matches this handle" in capsys.readouterr().err


def test_harness_status_is_registered() -> None:
    assert build_parser().parse_args(["harness", "status"]).harness_cmd == "status"


def test_harness_status_renders_probe_results(capsys: pytest.CaptureFixture[str]) -> None:
    from base.agents.birth.harness import HarnessProbe
    from base.api_contracts.agent_contract import Harness, ProbedHarnessModel
    from cli.commands.harness import cmd_harness_status

    rows = [
        HarnessProbe(Harness.MEIVA, "available", "Built-in runtime"),
        HarnessProbe(
            Harness.CODEX,
            "available",
            "Signed in",
            "/opt/bin/codex",
            False,
            (ProbedHarnessModel("gpt-test", ("low", "high"), "high"),),
        ),
        HarnessProbe(Harness.ANTIGRAVITY, "unknown", "Login check timed out", "/bin/agy", True),
    ]
    assert cmd_harness_status(rows) == 0
    assert capsys.readouterr().out.splitlines() == [
        "meiva  [available]  built in  Built-in runtime",
        "codex  [available]  /opt/bin/codex (off PATH)  Signed in",
        "  gpt-test  low, high (default: high)",
        "antigravity  [unknown]  /bin/agy  Login check timed out",
    ]
