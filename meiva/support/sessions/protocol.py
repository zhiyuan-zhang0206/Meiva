"""The abstract session-backend interface for the PTY service."""

from __future__ import annotations

import abc
from pathlib import Path


class SessionBackend(abc.ABC):
    """Abstract interface for long-running named process sessions."""

    @abc.abstractmethod
    def has_session(self, name: str) -> bool:
        """True if a session named ``name`` is currently alive (backend has-session)."""
        ...

    @abc.abstractmethod
    def new_session(
        self,
        name: str,
        cmd: str,
        cwd: Path,
        *,
        env: dict[str, str],
        login_shell: bool = True,
        exec_cmd: bool = True,
    ) -> bool:
        """Allocate a named PTY login shell with its environment and initial command.

        Returns True if allocation succeeds. An existing live session keeps
        its original command and environment.
        """
        ...

    # meiva:note
    # Availability tells a caller whether a failed allocation can be deferred until
    # the service is reachable.
    def service_available(self) -> bool:
        return True

    @abc.abstractmethod
    def kill_session(
        self,
        name: str,
        *,
        graceful: bool = False,
        timeout: float = 15.0,
        expected: bool = False,
    ) -> tuple[bool, str]:
        """Stop a named session and return whether closure was confirmed.

        The PTY service owns graceful-stop timing. It reports the mode as
        graceful, forced or noop, with absent sessions counting as noop.
        """
        ...

    @abc.abstractmethod
    def list_sessions(self, prefix: str = "") -> list[str]:
        """Names of all live sessions, optionally filtered by ``prefix`` (backend list)."""
        ...

    def session_started_at(self, name: str) -> float | None:  # noqa: ARG002 — base backend keeps no record
        """Epoch seconds when the session was launched, or None when it is not
        alive. Optional: a backend without a timestamp source answers None and
        consumers render no uptime for its sessions."""
        return None

    def session_started_ats(self, names: list[str]) -> dict[str, float | None]:
        """Launch epochs for MANY sessions in one call.

        Default: the per-session loop (`session_started_at` per name). A
        backend whose per-session read carries fixed overhead must
        override this with a batch call — a status snapshot fans out over
        every session serially, and 28 sessions blew past the roster's 3 s
        probe timeout, misreporting a healthy host offline."""
        return {name: self.session_started_at(name) for name in names}

    def session_log_path(self, name: str) -> Path | None:  # noqa: ARG002 — no log file for this backend
        """Return the transcript path when the backend keeps a transcript."""
        return None

    def send(self, name: str, text: str) -> None:
        """Type text; the caller submits the line separately."""
        raise NotImplementedError(f"{type(self).__name__} does not support send")

    def send_keys(self, name: str, *keys: str) -> None:
        """Send raw keys to a session's terminal."""
        raise NotImplementedError(f"{type(self).__name__} does not support send_keys")

    def capture_pane(self, name: str, lines: int = 200, *, scrollback: bool = True) -> str:
        """Capture output from a session's terminal."""
        raise NotImplementedError(f"{type(self).__name__} does not support capture_pane")

    def kill_session_with_verdict(
        self,
        name: str,
        *,
        graceful: bool = False,
        timeout: float = 15.0,
        expected: bool = False,
    ) -> tuple[bool, str, bool]:
        """Return closure, kill mode and whether the kill interrupted work.

        The service computes the verdict during the kill operation so the
        TTL reaper can notify the user about interrupted work.
        """
        raise NotImplementedError(f"{type(self).__name__} does not support kill verdicts")
