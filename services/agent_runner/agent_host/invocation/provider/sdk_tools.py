from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from pathlib import Path

from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.host.env.harness_binaries import meiva_python_env
from base.lm.harness.session.acp.transport import StdioMcpToolScope


def _no_grants(_pid: int | None) -> None:
    return None


@dataclass(frozen=True, slots=True)
class HostToolLaunch:
    socket_path: Path
    python: Path
    register: Callable[[int | None], AbstractContextManager[None]]
    renew_grants: Callable[[int | None], None] = _no_grants
    workspace_mcp: tuple[StdioMcpToolScope, ...] = ()
    may_spawn: bool = False
    may_identify: bool = True
    may_send: bool = True
    peer_tools: tuple[str, ...] = ()
    may_ask: bool = False
    may_close_question: bool = False
    may_set_steps: bool = False

    @property
    def enabled(self) -> bool:
        return any(
            (
                self.may_identify,
                self.may_send,
                self.may_spawn,
                self.may_ask,
                self.may_close_question,
                self.may_set_steps,
                self.peer_tools,
            )
        )

    def environment(self) -> dict[str, str]:
        return {
            **meiva_python_env(str(self.python)),
            HOST_SDK_SOCKET_ENV: str(self.socket_path),
        }


# meiva:note
# The `meiva.*` SDK registration of one provider process. A provider calls `follow` before it
# writes each input and `close` once the process is gone. The first `follow` registers the process
# for the agent and generation its tools were made for; later inputs to the same process only renew
# their per-input grants (Antigravity workspace reads), so a turn the CLI starts by itself, a
# background sub-agent and a background shell keep the SDK between and after host turns. A process
# that replaced an earlier one (Antigravity reopens its transport) gets a fresh registration.
# meiva:link base/lm/harness/docs/owner-turn.md
class ProcessSDKRegistration:
    def __init__(self) -> None:
        self._pid: int | None = None
        self._stack = ExitStack()

    def follow(self, tools: HostToolLaunch | None, pid: int | None) -> None:
        if tools is None:
            return
        if self._pid is not None and pid == self._pid:
            tools.renew_grants(pid)
            return
        self.close()
        _ = self._stack.enter_context(tools.register(pid))
        self._pid = pid

    def close(self) -> None:
        self._pid = None
        self._stack.close()
