# meiva:note
# The label a moved command's session gets and the text its caller reads.
from __future__ import annotations

from pathlib import Path

from meiva.shell import command_plan


def test_a_label_never_carries_an_environment_assignment() -> None:
    assert command_plan.command_label("API_KEY=hunter2 curl https://example.com") == "curl"


def test_the_command_text_stays_out_of_the_keepers_arguments(tmp_path: Path) -> None:
    argv = command_plan.keeper_argv(tmp_path, 3.0)
    assert argv[-1] == str(tmp_path)
    assert "sleep 3\n" in argv[2]
