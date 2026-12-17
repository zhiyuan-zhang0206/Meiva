"""Output capture for the exec node: the bounded sink the exec child's
stdout/stderr is pumped into.

`StreamingTextIO` is bounded by `exec_output_accumulation_max_chars`, so a
runaway print loop is truncated head+tail as it streams instead of growing the
agent host process until it is OOM-killed. It holds no exec control-flow state,
so it lives apart from the node's thread/cancel/dispatch logic.
"""

from __future__ import annotations

import io
import threading
from collections import deque

from ._result import StreamCap

# Spliced in where the accumulation budget dropped the middle, so a reader of
# the retained text sees the gap at the position it happened. It sits between
# the kept head and the kept tail — exactly the region `truncate_both_ends`
# drops downstream, which is why the same fact also travels structurally as a
# `StreamCap` for the envelope's banner.
_DROP_MARKER = (
    "\n\n[... {dropped:,} chars dropped here DURING execution: output exceeded the "
    "{budget:,}-char accumulation budget ({produced:,} chars produced in total). "
    "The dropped middle was never stored anywhere ...]\n\n"
)


class StreamingTextIO(io.TextIOBase):
    """Receiver for exec-code `print(...)` / sys.stderr.write.

    Accumulates writes under a fixed character budget (thread-safe
    lock-protected — agents rarely write from multiple threads but some stdlib
    logging / threading paths do).

    The budget uses the same head+tail discipline as the downstream envelope:
    the first half is pinned (an overview / a `help()` listing) and the last
    half is a rolling window (the result / traceback), so a runaway print loop
    is bounded in memory instead of growing until the process is OOM-killed.
    Execution is NOT interrupted — the agent gets the truncated output with an
    explicit marker and can self-correct.

    Differences from stdlib `io.StringIO`: writes are lock-protected and
    bounded; exposes `cap()` for the envelope layer to learn the true produced
    length.
    """

    def __init__(self, max_chars: int) -> None:
        super().__init__()
        self._budget = max_chars
        self._head_budget = max_chars // 2
        self._tail_budget = max_chars - self._head_budget
        self._head = io.StringIO()
        self._head_chars = 0
        self._tail: deque[str] = deque()
        self._tail_chars = 0
        self._produced_chars = 0
        self._lock = threading.Lock()

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        n = len(s)
        with self._lock:
            self._produced_chars += n
            if self._head_chars < self._head_budget:
                take = min(self._head_budget - self._head_chars, n)
                self._head.write(s[:take])
                self._head_chars += take
                s = s[take:]
            if s:
                self._tail.append(s)
                self._tail_chars += len(s)
                self._trim_tail()
        return n

    def _trim_tail(self) -> None:
        """Drop from the left of the rolling tail until it fits its budget.
        Caller holds the lock. A single oversized write is sliced rather than
        dropped whole, so the tail is always exactly its budget once breached."""
        over = self._tail_chars - self._tail_budget
        while over > 0:
            left = self._tail[0]
            if len(left) <= over:
                self._tail.popleft()
                self._tail_chars -= len(left)
                over -= len(left)
            else:
                self._tail[0] = left[over:]
                self._tail_chars -= over
                over = 0

    def _breached(self) -> bool:
        """Caller holds the lock."""
        return self._produced_chars > self._budget

    def getvalue(self) -> str:
        """The retained text — the full output, or head + drop marker + tail
        once the accumulation budget was breached."""
        with self._lock:
            head, tail = self._head.getvalue(), "".join(self._tail)
            if not self._breached():
                return head + tail
            dropped = self._produced_chars - self._head_chars - self._tail_chars
            marker = _DROP_MARKER.format(
                dropped=dropped, budget=self._budget, produced=self._produced_chars
            )
            return head + marker + tail

    def cap(self) -> StreamCap | None:
        """The accumulation-cap record, or None when the output fit the budget."""
        with self._lock:
            if not self._breached():
                return None
            return StreamCap(produced_chars=self._produced_chars, budget_chars=self._budget)
