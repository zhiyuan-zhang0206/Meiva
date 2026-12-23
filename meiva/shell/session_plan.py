# meiva:note
# What a shell session may be called and live for, as functions of values. The SDK entries ask these what a name or a lifetime means.
# meiva:link meiva/shell/docs/shell.md
from __future__ import annotations

import math
import re

# meiva:note
# A session name is a lowercase slug starting with a letter: it rides inside the session identifier (after the numeric id), so the charset stays conservative and the leading letter keeps it visually distinct from the id it follows.
_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")

# meiva:note
# 24 hours: the cap on a user-facing session.
MAX_TTL_SECONDS = 86_400

# meiva:note
# 72 hours: the absolute cap for every new or renewed persistent shell, including
# system-owned watcher sessions. Existing rows can carry an older, longer deadline;
# readers intentionally accept those rows until their natural cleanup.
MAX_SYSTEM_TTL_SECONDS = 259_200


# meiva:note
# A non-finite or non-positive ttl is refused on every path: a session whose deadline has already passed must never be created. User sessions stay capped at 24 hours; `system=True` marks a watcher spawn, which may use up to the fleet-wide 72-hour absolute cap.
def validate_ttl(ttl: float, *, system: bool = False) -> float:
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("ttl must be finite and greater than zero")
    max_ttl = MAX_SYSTEM_TTL_SECONDS if system else MAX_TTL_SECONDS
    if ttl > max_ttl:
        hours = max_ttl // 3600
        raise ValueError(f"ttl must be at most {max_ttl} seconds ({hours} hours)")
    return ttl


def validate_name(name: str | None) -> None:
    if name is not None and not _NAME_RE.fullmatch(name):
        raise ValueError(
            f"session name {name!r} invalid — use a lowercase slug like 'dev-server' "
            "([a-z][a-z0-9-]*)"
        )
