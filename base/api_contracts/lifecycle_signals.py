# meiva:note
# Pure framework lifecycle exit signals.

from __future__ import annotations

from base.host.exit_codes import IDLE_EXIT_CODE, SYSTEM_HALT_EXIT_CODE

__all__ = [
    "AgentRestart",
    "LifecycleExit",
    "SystemHalt",
]


# meiva:note
# Base for framework lifecycle signals — inherits SystemExit
# (not Exception), so broad try/except Exception won't accidentally
# swallow lifecycle transitions.
class LifecycleExit(SystemExit):
    pass


# meiva:note
# Raised on the success path of `restart()` and `update()`. Your
# process exits and a fresh one comes up under the same agent id.
class AgentRestart(LifecycleExit):
    def __init__(self) -> None:
        super().__init__(IDLE_EXIT_CODE)


# meiva:note
# Raised by `compact()` — framework takes over history compaction, replacing the history with
# `summary`. Agent doesn't raise directly.
class SystemHalt(LifecycleExit):
    def __init__(self, summary: str) -> None:
        super().__init__(SYSTEM_HALT_EXIT_CODE)
        self.summary = summary
