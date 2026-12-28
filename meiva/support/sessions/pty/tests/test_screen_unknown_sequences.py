"""A control sequence the screen model cannot take costs that sequence, not the output after it."""

from __future__ import annotations

import pytest

from meiva.support.sessions.pty.screen import PtyScreen


@pytest.mark.parametrize(
    "sequence",
    [
        b"\x1b[?4m",  # vim asks for the key protocol at startup
        b"\x1b[?1001r",  # Midnight Commander restores the mouse mode
        b"\x1b[1;2;3H",  # one parameter too many
        b"\x1b[5J",  # an erase that does not exist
        b"\x1b[\xc2\xb2A",  # a digit that is no number
    ],
    ids=["vim", "mc", "extra-parameter", "unknown-erase", "superscript"],
)
def test_output_after_a_sequence_the_model_cannot_take_is_on_the_screen(sequence: bytes) -> None:
    screen = PtyScreen()
    screen.feed(b"before " + sequence + b"after\r\nnext \x1b[1mline\x1b[0m\r\n")
    assert screen.render().split("\n") == ["before after", "next line"]
