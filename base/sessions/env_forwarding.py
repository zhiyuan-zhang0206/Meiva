"""Checkout activation and command handoff for session shells."""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from base.host.env.harness_binaries import MACOS_GNU_BIN_DIRS
from base.host.system.backend import get_backend

# Keep this in sync with the provisioned Node locations in scripts/provision/node.sh.
FRONTEND_TOOLCHAIN_DIRS: tuple[str, ...] = (
    *MACOS_GNU_BIN_DIRS,
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
)
_FRONTEND_TOOLCHAIN_DIRS = FRONTEND_TOOLCHAIN_DIRS


# meiva:note
# Return a POSIX PATH that can resolve the provisioned Node toolchain.
#
# `scripts/provision/node.sh` installs Node through Homebrew on macOS and through apt on Linux,
# and installs `pnpm` into the global Node prefix. Non-login remote shells do not reliably inherit
# the Homebrew directories, so the frontend cannot rely on a shell profile to find `pnpm`. Keep
# the provisioned locations ahead of the inherited path, while preserving every caller-specific
# directory after them.
def frontend_toolchain_path(inherited_path: str) -> str:
    seen: set[str] = set()
    dirs = (*_FRONTEND_TOOLCHAIN_DIRS, *inherited_path.split(os.pathsep))
    return os.pathsep.join(
        directory
        for directory in dirs
        if directory and not (directory in seen or seen.add(directory))
    )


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


def venv_activation_prefix(*, venv: Path | None = None) -> str:
    """A POSIX-shell snippet that activates this checkout's `.venv` for a session
    daemon command. Prepend it INSIDE the session command (right after
    `cd <repo>`), e.g. ``cd <repo> && {venv_activation_prefix()}<cmd>``.

    Why in the command and not via the forwarded env: daemon sessions run under
    a login shell (`bash -lc`, so the profile is sourced), and the login profile
    — macOS `path_helper` especially — rebuilds PATH from scratch, dropping any
    venv prefix the forwarded env carried (VIRTUAL_ENV survives, PATH does not). Re-exporting here, after the
    profile has run, is what makes a daemon that execs a bare binary off PATH
    work — a daemon that shells out to bare `meiva` / `python` resolves them
    into the venv. It also
    injects the provisioned Node locations after the venv, because the frontend
    session runs bare `npm` after that profile has had a chance to discard PATH.
    """
    from base.host.runtime_interpreter import runtime_venv

    resolved_venv = runtime_venv() if venv is None else venv
    bindir = resolved_venv / get_backend().venv_bin_dir_name()
    toolchain_path = frontend_toolchain_path("")
    toolchain_suffix = f"{os.pathsep}{toolchain_path}" if toolchain_path else ""
    return (
        f"export VIRTUAL_ENV={shlex.quote(str(resolved_venv))} && "
        f"export PATH={shlex.quote(str(bindir))}{toolchain_suffix}${{PATH:+:$PATH}} && "
    )


# Shell operators that chain a command line into more than one command, so a
# blanket `exec ` prefix would apply to the wrong stage (`exec cd foo && bar`
# execs `cd` and never runs `bar`). Matched as shlex TOKENS, not substrings, so
# an `&` or `|` inside a quoted argument (a URL, a regex) is not mistaken for
# one. Redirections are deliberately absent: `exec cmd > log` is a single
# command and behaves exactly as intended.
_CHAINING_TOKENS = frozenset({"&&", "||", ";", "|", "&", "(", ")", "{", "}"})

# Splits a command line into its chained stages. Quote-blind on purpose: it only
# LOCATES an existing hand-off, so a mis-split can at worst fail to find one —
# which falls through to the quote-aware compound check below, i.e. toward the
# loud error and never toward a silent pass-through.
_CHAIN_SPLIT = re.compile(r"&&|\|\||;")


def _execs_its_final_stage(cmd: str) -> bool:
    """True when `cmd` already hands its pid over on the stage that ends up
    supervised — the LAST one in a `&&` / `||` / `;` chain.

    Anchored to that stage rather than matching `exec` anywhere in the line. A
    bare `exec` somewhere else (inside a `-c` script, or mid-chain where it would
    strand every later stage) is not a hand-off, and treating it as one would
    return the command unwrapped — restoring exactly the invisible failure this
    module exists to prevent: a wrapper shell that outlives its daemon and
    swallows the graceful-stop SIGTERM. Anything this does not recognise as a
    hand-off is either prefixed or rejected, both of which are loud.
    """
    return _CHAIN_SPLIT.split(cmd)[-1].lstrip().startswith("exec ")


def exec_into(cmd: str) -> str:
    """Make the session's login shell `exec` into `cmd`, so the wrapper shell
    does not survive as a process between the supervisor and the daemon.

    Without this the supervisor records the *shell's* pid while the daemon runs
    as its child, and a graceful stop's SIGTERM lands on the shell: a
    non-interactive bash waiting on a foreground child neither forwards the
    signal nor exits before that child does, so the daemon never learns it was
    asked to stop. Every graceful stop then burns its full timeout and ends in
    the SIGKILL fallback — no daemon's cleanup ever runs. `exec` collapses the
    wrapper so the recorded pid IS the daemon and the supervisor's whole kill
    layer ("SIGTERM the recorded pid, let it run its finally") holds for
    services the way it already holds for agents, which are launched from an
    argv with no shell in between.

    A compound command must place its own `exec` on the stage it wants
    supervised (`build && exec serve`) — prefixing one here would exec the
    first stage. That is a hard error, not a silent pass-through: the failure it
    would otherwise cause is invisible (a service that stops 15s slower and
    never runs its cleanup), so it has to surface at launch. For the same reason
    only an `exec` on the FINAL stage counts as already handing the pid over
    (`_execs_its_final_stage`); one anywhere else is not a hand-off and does not
    buy the command a pass.

    Raises:
        ValueError: `cmd` is compound and does not `exec` anything itself.
    """
    if _execs_its_final_stage(cmd):
        return cmd
    try:
        tokens = shlex.split(cmd)
    except ValueError as exc:  # unbalanced quotes — not a command shape we can reason about
        raise ValueError(f"session command is not parseable as a shell command: {cmd!r}") from exc
    chained = any(tok in _CHAINING_TOKENS for tok in tokens)
    # Belt-and-braces for an unspaced chain (`build&&serve`), which survives
    # tokenisation as one word. These never occur inside a real argument.
    chained = chained or any(op in cmd for op in ("&&", "||", "\n"))
    if chained:
        raise ValueError(
            f"session command is compound but never execs, so the wrapper shell would "
            f"outlive it and swallow the graceful-stop SIGTERM: {cmd!r}. Put `exec` on "
            f"the stage that should be supervised (e.g. `pnpm run build && exec pnpm run start`)."
        )
    return f"exec {cmd}"
