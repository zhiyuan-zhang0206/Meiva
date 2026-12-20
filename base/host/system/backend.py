"""POSIX OS abstraction — unifies macOS and Linux platform
differences behind a common interface, following the ``meiva/support/sessions/backend.py``
provider pattern.

Module-level ``get_backend()`` returns the platform-appropriate backend
(stateless, built per call).
Callers use the same ``PlatformBackend`` protocol regardless of platform;
the backend is selected by ``is_macos()`` in ``base.native_process.os_platform``.

Design:
  - Abstract methods are the operations that differ by platform.
  - Concrete capability-query methods (``supports_*``) have sensible defaults
    that each subclass can override.
"""

from __future__ import annotations

import abc
import subprocess
from pathlib import Path

from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import ProcessKind
from base.native_process.os_platform import is_linux, is_macos

PG_BIN_LINUX = Path("/usr/lib/postgresql/17/bin")


def brew_prefix(formula: str = "") -> Path:
    cmd = ["brew", "--prefix", *([formula] if formula else [])]
    try:
        out = run_bounded(
            ProcessKind.TOOL,
            cmd,
            10,
            capture_output=True,
            text=True,
            env=child_environment(ProcessKind.TOOL),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return Path("/opt/homebrew")
    return Path(out.stdout.strip() or "/opt/homebrew")


# ---------------------------------------------------------------------------
# Abstract interface
# ---------------------------------------------------------------------------


class PlatformBackend(abc.ABC):
    """Abstract interface for OS-platform operations.

    Each method that differs by platform is abstract; a backend for a new
    platform is one new class implementing every abstract method.
    """

    # -- venv ---------------------------------------------------------------

    @abc.abstractmethod
    def venv_bin_dir_name(self) -> str:
        """The name of the virtualenv binary directory (``"bin"``)."""
        ...

    def venv_launcher(self, name: str, *, root: Path | None = None) -> Path:
        """Absolute path to a console script the virtualenv installs (``"meiva"``,
        ``"uv"``, …) — ``.venv/bin/<name>``.

        `root` is the checkout holding the ``.venv`` (defaults to this one's repo
        root); the agent-runner self-update passes the repo it is upgrading.
        """
        from base.host.runtime_interpreter import runtime_venv

        return runtime_venv(checkout=root) / self.venv_bin_dir_name() / name

    # -- PostgreSQL ---------------------------------------------------------

    @abc.abstractmethod
    def pg_binary_path(self, name: str) -> Path | None:
        """Resolve a PostgreSQL binary name to a full path, or ``None`` when
        the host has no known installation.

        The vendored relocatable Postgres (``meiva_meta_harness.cluster.dataplane.runtime_binaries``) is
        checked first; only when absent does the platform default apply.
        """
        ...


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------


class MacPlatformBackend(PlatformBackend):
    """macOS backend (darwin)."""

    # -- venv --

    def venv_bin_dir_name(self) -> str:
        return "bin"

    # -- PostgreSQL --

    def pg_binary_path(self, name: str) -> Path | None:
        return brew_prefix("postgresql@17") / "bin" / name


# ---------------------------------------------------------------------------
# Linux
# ---------------------------------------------------------------------------


class LinuxPlatformBackend(PlatformBackend):
    """Linux backend."""

    # -- venv --

    def venv_bin_dir_name(self) -> str:
        return "bin"

    # -- PostgreSQL --

    def pg_binary_path(self, name: str) -> Path | None:
        return PG_BIN_LINUX / name


# ---------------------------------------------------------------------------
# Platform selection
# ---------------------------------------------------------------------------


def backend_for_system(system: str) -> PlatformBackend:
    if system == "darwin":
        return MacPlatformBackend()
    if system == "linux":
        return LinuxPlatformBackend()
    raise RuntimeError("unsupported host platform for OS jobs")


def get_backend() -> PlatformBackend:
    """Return the platform-appropriate ``PlatformBackend`` (stateless: built per call)."""
    system = "darwin" if is_macos() else "linux" if is_linux() else ""
    return backend_for_system(system)
