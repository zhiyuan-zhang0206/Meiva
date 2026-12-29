"""The execution owner's complete, unsampled public SDK-call counts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from threading import Lock

from base.api_contracts.runtime.events import SdkCall as SdkCall


@dataclass(frozen=True)
class SdkCallTally:
    """Shared by calls and threads belonging to one explicit execution context."""

    _counts: dict[str, int] = field(default_factory=dict[str, int], init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def add(self, fn: str) -> None:
        """Count one admitted invocation, including a body that failed."""
        with self._lock:
            self._counts[fn] = self._counts.get(fn, 0) + 1

    def snapshot(self) -> dict[str, int]:
        """Copy completed call counts while other execution threads may still run."""
        with self._lock:
            return dict(self._counts)


def tally_entries(tally: Mapping[str, int]) -> list[dict[str, object]]:
    """Materialize a recording tally as the wire list that rides the exec result:
    ``[{"method": "<ns>.<fn>", "count": N}, ...]``, sorted by descending count then
    method — the collapsed-code chip's render order (JSON dicts, one per fn)."""
    entries: list[dict[str, object]] = []
    for fn, count in sorted(tally.items(), key=lambda item: (-item[1], item[0])):
        entries.append({"method": fn, "count": count})
    return entries
