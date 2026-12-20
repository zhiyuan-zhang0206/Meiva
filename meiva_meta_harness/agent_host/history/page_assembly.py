"""Assemble complete timeline groups within the current page budget."""

from collections.abc import Sequence
from dataclasses import dataclass, field


@dataclass(slots=True)
class PageAssembly[Entry, Position]:
    """Pack complete groups in source order and continue from the last group accepted."""

    byte_limit: int | None
    entries: list[Entry] = field(default_factory=list, init=False)
    _position: Position | None = field(default=None, init=False)
    _bytes: int = field(default=0, init=False)

    @property
    def full(self) -> bool:
        return self.byte_limit is not None and self._bytes >= self.byte_limit

    def append(self, group: Sequence[Entry], *, before: Position, size: int) -> bool:
        total = self._bytes + size
        if self.entries and self.byte_limit is not None and total > self.byte_limit:
            return False
        self.entries.extend(group)
        self._position, self._bytes = before, total
        return True

    def continuation(self, *, more: bool) -> Position | None:
        return self._position if more else None
