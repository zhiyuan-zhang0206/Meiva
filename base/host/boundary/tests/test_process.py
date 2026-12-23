# meiva:note
# `base.host.boundary.process`: a finished child's streams read as text.

from __future__ import annotations

import subprocess

import pytest

from base.host.boundary.process import stderr_text, stdout_text


def test_a_bytes_stream_means_text_true_was_forgotten() -> None:
    done = subprocess.CompletedProcess[object]([], 0, b"out", b"err")
    with pytest.raises(TypeError, match="was text=True passed"):
        stdout_text(done)
    with pytest.raises(TypeError, match="was text=True passed"):
        stderr_text(done)
