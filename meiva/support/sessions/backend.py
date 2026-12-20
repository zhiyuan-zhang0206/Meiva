from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from base.paths import logs_path, run_dir
from meiva.support.sessions.protocol import SessionBackend
from meiva.support.sessions.pty import client
from meiva.support.sessions.pty.keys import keys_to_bytes
from meiva.support.sessions.pty.paths import service_socket_path

_log = logging.getLogger(__name__)


class PtySessionBackend(SessionBackend):
    def __init__(self, config: client.PtyClientConfig, home: Path) -> None:
        self._config = config
        self._socket = config.socket_path
        self._home = home

    def has_session(self, name: str) -> bool:
        return client.has_session(name, socket_path=self._config.socket_path)

    def new_session(
        self,
        name: str,
        cmd: str,
        cwd: Path,
        *,
        env: dict[str, str],
        login_shell: bool = True,
        exec_cmd: bool = True,  # noqa: ARG002
    ) -> bool:
        # meiva:note
        # PTY sessions carry the child environment through the service request and report
        # allocation refusal as False. The interactive login shell stays alive after its command.
        # meiva:link meiva/support/sessions/docs/session-backend.md
        if not login_shell:
            raise NotImplementedError(f"{type(self).__name__} only creates login shells")
        try:
            client.create_session(name, str(cwd), env, cmd or None, config=self._config)
        except (client.ServiceError, client.ServiceUnavailableError) as exc:
            _log.warning("pty session allocation failed for %s: %s", name, exc)
            return False
        return True

    def service_available(self) -> bool:
        # meiva:note
        # A ping is the one question an absent service answers differently: `list` and `has` report an absent service as "no sessions", so a caller that read those would admit nothing and still call the service healthy. A live service answers ping.
        # meiva:link meiva/support/sessions/docs/session-backend.md
        return client.service_available(socket_path=self._config.socket_path)

    def send(self, name: str, text: str) -> None:
        self._call("send", name, client.send, name, text.encode(), socket_path=self._socket)

    def send_keys(self, name: str, *keys: str) -> None:
        self._call(
            "send_keys", name, client.send, name, keys_to_bytes(keys), socket_path=self._socket
        )

    def capture_pane(self, name: str, lines: int = 200, *, scrollback: bool = True) -> str:
        return self._call(
            "capture",
            name,
            client.capture,
            name,
            lines,
            scrollback=scrollback,
            socket_path=self._socket,
        )

    @staticmethod
    def _call[T](op: str, name: str, call: Callable[..., T], *args: object, **kwargs: object) -> T:
        # meiva:link meiva/support/sessions/docs/session-backend.md
        try:
            return call(*args, **kwargs)
        except (client.ServiceError, client.ServiceUnavailableError) as exc:
            raise RuntimeError(f"pty {op} {name!r} failed: {exc}") from exc

    def kill_session(
        self,
        name: str,
        *,
        graceful: bool = False,
        timeout: float = 15.0,
        expected: bool = False,
    ) -> tuple[bool, str]:
        ok, mode, _interrupted = self.kill_session_with_verdict(
            name, graceful=graceful, timeout=timeout, expected=expected
        )
        return ok, mode

    def kill_session_with_verdict(
        self,
        name: str,
        *,
        graceful: bool = False,
        timeout: float = 15.0,
        expected: bool = False,
    ) -> tuple[bool, str, bool]:
        # meiva:link meiva/support/sessions/docs/session-backend.md
        del timeout, expected
        try:
            verdict = client.kill(name, graceful=graceful, socket_path=self._socket)
        except (client.ServiceError, client.ServiceUnavailableError) as exc:
            _log.warning("pty kill of %s failed: %s", name, exc)
            return False, "graceful" if graceful else "forced", True
        return True, verdict.mode, verdict.interrupted

    def list_sessions(self, prefix: str = "") -> list[str]:
        return [info.name for info in client.list_sessions(prefix, socket_path=self._socket)]

    def session_started_at(self, name: str) -> float | None:
        return self.session_started_ats([name])[name]

    def session_started_ats(self, names: list[str]) -> dict[str, float | None]:
        # meiva:note
        # A timestamp batch answers every requested name from one service listing; absent names map to None and an empty request returns an empty mapping.
        # meiva:link meiva/support/sessions/docs/session-backend.md
        if not names:
            return {}
        started = {
            info.name: info.started_at for info in client.list_sessions(socket_path=self._socket)
        }
        return {name: started.get(name) for name in names}

    def session_log_path(self, name: str) -> Path | None:
        return logs_path(self._home) / f"{name}.out.log"


# meiva:link meiva/support/sessions/docs/session-backend.md
def get_shell_backend(*, home: Path) -> SessionBackend:
    # meiva:note
    # The shell backend of `home`: the PTY service listening under its run directory, and the
    # transcripts under its logs directory.
    return PtySessionBackend(
        client.PtyClientConfig(socket_path=service_socket_path(run_dir(home))), home
    )
