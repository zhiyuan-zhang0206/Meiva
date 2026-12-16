from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from cli.parsers import build_parser


def _top_choices() -> set[str]:
    p = build_parser()
    actions = [a for a in p._actions if a.dest == "cmd"]
    assert actions, "no 'cmd' subparser action found"
    choices = actions[0].choices
    assert choices is not None
    return set(choices)


def test_core_verbs_exist() -> None:
    assert {"pty", "agents", "firewall", "observability", "schedules"} <= _top_choices()


def test_retired_lifecycle_verbs_are_not_commands() -> None:
    assert not {"start", "stop", "restart", "status", "cluster", "init", "auth"} & _top_choices()


def test_help_builds_parser_config_free(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEIVA_")}
    env["MEIVA_HOME"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "cli.main", "--help"],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"`meiva --help` failed config-free:\n{proc.stderr}"
    assert proc.stdout.startswith("usage: meiva")
