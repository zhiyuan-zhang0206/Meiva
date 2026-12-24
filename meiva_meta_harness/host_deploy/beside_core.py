"""The steps of a rollout or a start that are beside the Host's core.

Only a Host whose core does not serve makes such an operation fail. Whatever else goes wrong is
collected here and reported line by line, and the operation goes on to the next service.
"""

import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Final

from .contracts import Monotonic, Sleep

_log = logging.getLogger(__name__)
_POLL_S: Final = 0.25

# What is wrong now, one line each; nothing when all is well.
type Check = Callable[[], tuple[str, ...]]


@dataclass(slots=True)
class BesideCore:
    monotonic: Monotonic
    sleep: Sleep
    _failed: list[str] = field(default_factory=list[str], init=False)
    _checks: dict[str, Check] = field(default_factory=dict[str, Check], init=False)

    @contextmanager
    def step(self, name: str) -> Generator[None]:
        """Do one thing for the service `name`; an error ends this step and nothing else."""
        try:
            yield
        except Exception as error:
            _log.warning("%s is degraded: %s", name, error, exc_info=True)
            self._failed.append(f"{name}: {error}")

    def expect(self, name: str, check: Check) -> None:
        """Have `settle` wait until `check` finds nothing wrong."""
        self._checks[name] = check

    # meiva:note
    # All services are awaited together, under one deadline: one after the other, a few that stay
    # down would outlast the time the caller waits for the reply, and a host that is live would be
    # reported as failed.
    def settle(self, timeout_s: float) -> tuple[str, ...]:
        """What is wrong once everything works or the time is up, one line each."""
        deadline = self.monotonic() + timeout_s
        while (found := self._found()) and self.monotonic() < deadline:
            self.sleep(_POLL_S)
        return (*self._failed, *found)

    def _found(self) -> tuple[str, ...]:
        lines: list[str] = []
        for name, check in self._checks.items():
            try:
                lines.extend(check())
            except Exception as error:
                lines.append(f"{name}: {error}")
        return tuple(lines)
