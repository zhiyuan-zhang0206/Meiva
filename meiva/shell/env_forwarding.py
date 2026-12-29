"""Checkout activation and command handoff for session shells."""

from __future__ import annotations

from pathlib import Path


def cwd_is_inside_checkout(session_cwd: Path, checkout_root: Path) -> bool:
    """Whether a session cwd may select this checkout's virtualenv.

    A stable checkout can host disposable sibling worktrees. They are
    lexically below the checkout but must not inherit its ``VIRTUAL_ENV``.
    """
    session_cwd = session_cwd.resolve()
    checkout_root = checkout_root.resolve()
    return (
        session_cwd.is_relative_to(checkout_root)
        and not session_cwd.is_relative_to(checkout_root / ".worktrees")
        and not session_cwd.is_relative_to(checkout_root / ".claude" / "worktrees")
    )
