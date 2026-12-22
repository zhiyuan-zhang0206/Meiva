# meiva:note
# The label a moved command's session gets and the text its caller reads.
from __future__ import annotations

from pathlib import Path

import pytest

from meiva.shell import command_plan


@pytest.mark.parametrize(
    ("cmd", "label"),
    [
        ("uv run pytest tests -q", "uv-run-pytest"),
        ("cd /work/repo && make build", "make-build"),
        ("./scripts/build.sh --fast", "build-sh"),
        ("API_KEY=hunter2 curl https://example.com", "curl"),
        ("(true)", "command"),
        ("7z x", "z-x"),
    ],
)
def test_a_label_is_a_slug_of_the_first_plain_words(cmd: str, label: str) -> None:
    assert command_plan.command_label(cmd) == label


def test_the_message_names_the_shell_the_log_and_the_last_output() -> None:
    text = command_plan.moved_message(
        session_id=7,
        pid=42,
        output_path="/ws/.shell_logs/7_make.log",
        stdout="".join(f"line {n}\n" for n in range(100)),
        stderr="",
        elapsed_s=30.2,
    )
    assert "after 30 s, so it moved to background shell 7 (PID 42)" in text
    assert "Statements after this call did not run." in text
    assert "/ws/.shell_logs/7_make.log" in text
    assert "meiva.shell.sessions.capture(7)" in text
    assert "meiva.shell.sessions.kill(7)" in text
    assert "line 99" in text
    assert "line 79\n" not in text
    assert "No stderr so far." in text


def test_the_command_text_stays_out_of_the_keepers_arguments(tmp_path: Path) -> None:
    argv = command_plan.keeper_argv(tmp_path, 3.0)
    assert argv[-1] == str(tmp_path)
    assert "sleep 3\n" in argv[2]
