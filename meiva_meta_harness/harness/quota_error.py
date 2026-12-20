"""Quota exhaustion raised by a native CLI operation."""

from datetime import datetime


class HarnessQuotaExhaustedError(RuntimeError):
    def __init__(
        self, detail: str, *, resets_at: datetime | None = None, replayable: bool = False
    ) -> None:
        super().__init__(detail)
        self.resets_at = resets_at
        self.replayable = replayable
