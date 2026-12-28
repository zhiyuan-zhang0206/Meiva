from __future__ import annotations

import re
from dataclasses import dataclass

_RECORD_ID = re.compile(r"record:v1:([0-9]{1,19}):([A-Za-z0-9][A-Za-z0-9_.-]{0,255}):[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class RecordQuoteCoordinates:
    offset: int
    session: str


def record_quote_coordinates(identity: str) -> RecordQuoteCoordinates | None:
    match = _RECORD_ID.fullmatch(identity)
    if match is None:
        return None
    offset = int(match[1])
    return RecordQuoteCoordinates(offset, match[2]) if offset < 2**63 else None
