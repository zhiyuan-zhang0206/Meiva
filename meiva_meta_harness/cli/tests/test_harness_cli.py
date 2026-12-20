from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from meiva_meta_harness.cli import main as _main
from meiva_meta_harness.cli.commands.harness import cmd_harness_verify_sessions
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime
from meiva_meta_harness.cli.parsers import build_parser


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
    assert (
        "7509.json: single-slot layout" in err
        and "old-layout records are converted by the one-time migration" in err
    )
    assert (
        build_parser().parse_args(["harness", "verify-sessions"]).harness_cmd == "verify-sessions"
    )


def test_harness_status_is_registered() -> None:
    assert build_parser().parse_args(["harness", "status"]).harness_cmd == "status"


def test_harness_status_runs_the_real_parser_handler(
    tmp_path: Path, command_runtime: CommandRuntime, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "codex", "agy"):
        binary = bin_dir / name
        _ = binary.write_text(
            "#!/bin/sh\nprintf '%s\\n' 'not logged in' >&2\nexit 1\n", encoding="utf-8"
        )
        binary.chmod(0o755)
    runtime = replace(
        command_runtime,
        host=replace(command_runtime.host, environ={"PATH": str(bin_dir)}),
    )
    args = _main.parse_command_args(["harness", "status"])
    args.runtime = runtime

    assert args.func(args) == 0

    lines = capsys.readouterr().out.splitlines()
    assert (
        lines[0] == "meiva  [available]  built in  built-in runtime; needs no external CLI or login"
    )
    assert len(lines) == 4


def test_harness_status_renders_probe_results(capsys: pytest.CaptureFixture[str]) -> None:
    from base.api_contracts.agent_contract import Harness, ProbedHarnessModel
    from meiva_meta_harness.cli.commands.harness import cmd_harness_status
    from meiva_meta_harness.domain.birth.harness import HarnessProbe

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
