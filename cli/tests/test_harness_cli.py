from __future__ import annotations

from pathlib import Path

import pytest

from cli.commands.harness import cmd_harness_verify_sessions
from cli.parsers import build_parser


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
