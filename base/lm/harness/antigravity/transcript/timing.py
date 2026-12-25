from __future__ import annotations

import re
from decimal import Decimal

_DURATION = re.compile(r"[0-9]+(?:\.[0-9]{1,9})?s\Z")
_MAX_SAFE_MS = 9_007_199_254_740_991


def duration_ms(value: object) -> int | None:
    if not isinstance(value, str) or len(value) > 40 or not _DURATION.fullmatch(value):
        return None
    milliseconds = Decimal(value[:-1]) * 1000
    return int(milliseconds) if milliseconds <= _MAX_SAFE_MS else None
