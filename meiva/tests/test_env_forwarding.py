"""Tests for session shell activation."""

from __future__ import annotations

import pytest

from meiva.support.sessions import env_forwarding


@pytest.mark.parametrize("shell_path", ["/usr/bin:/bin", "/bin"])
def test_frontend_toolchain_path_is_independent_of_shell_profile(shell_path: str) -> None:
    """The Node locations are injected even when a remote shell exports only system dirs."""
    expected = [
        *env_forwarding.MACOS_GNU_BIN_DIRS,
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    assert (
        env_forwarding.frontend_toolchain_path(shell_path).split(":")[: len(expected)] == expected
    )


def test_venv_activation_prefix_omits_an_empty_path_entry() -> None:
    """An empty login-shell PATH does not add the working directory to lookup."""
    assert "${PATH:+:$PATH}" in env_forwarding.venv_activation_prefix()
