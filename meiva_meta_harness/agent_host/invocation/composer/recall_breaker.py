# meiva:link meiva_builtins/features/memory/docs/memory-recall.md
from __future__ import annotations

from dataclasses import dataclass, field

from base.clock import Timers
from base.log import logger

# meiva:note
# One slow search is ordinary jitter; three in a row, with no answer to any Agent in between, is an
# outage. The cooldown is what an outage still costs (one full deadline per minute, on one input) and
# also the longest Recall stays away after the service is back.
TIMEOUTS_TO_OPEN = 3
COOLDOWN_S = 60.0


# meiva:note
# Every Agent on a Host searches through the same `memory-search` service, so the Host keeps one
# breaker for all of them. Only a search that used up its deadline counts: that wait is the harm, and
# a search that fails at once delays nothing.
@dataclass(slots=True)
class RecallBreaker:
    """Stops Memory Recall from waiting on a search service that keeps timing out."""

    timers: Timers
    _timeouts: int = field(default=0, init=False)
    _retry_at: float = field(default=0.0, init=False)

    def admits(self) -> bool:
        """Whether to search now. After a cooldown one caller is admitted as the probe."""
        if self._timeouts < TIMEOUTS_TO_OPEN:
            return True
        now = self.timers.monotonic()
        if now < self._retry_at:
            return False
        # The probe starts the next cooldown itself, so one that is cancelled leaves nothing to undo.
        self._retry_at = now + COOLDOWN_S
        return True

    def answered(self) -> None:
        self._timeouts = 0

    def timed_out(self) -> None:
        self._timeouts += 1
        if self._timeouts >= TIMEOUTS_TO_OPEN:
            self._retry_at = self.timers.monotonic() + COOLDOWN_S
            logger.warning(
                "[passive-recall] {} searches in a row timed out, skipping Memory Recall for {:.0f}s",
                self._timeouts,
                COOLDOWN_S,
                event="passive_recall_paused",
                timeouts=self._timeouts,
            )
