# meiva:note
# The schedule slot a runner hands a script in `MEIVA_SCHEDULED_FOR`. The script's entry reads
# the variable once and validates it here; a missing, non-ISO or naive value stops the script
# before it can act on the wrong slot. The schedule row id and process identity belong to
# `base.agents.context.identity`.
# meiva:link schedules/README.md

from __future__ import annotations

from datetime import UTC, datetime

from base.agents.context.identity import SCHEDULED_FOR_ENV

__all__ = ["parse_scheduled_for"]


def parse_scheduled_for(raw: str | None) -> datetime:
    if raw is None or not raw.strip():
        raise ValueError(f"{SCHEDULED_FOR_ENV} is not set")
    try:
        scheduled_for = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{SCHEDULED_FOR_ENV} must be an ISO datetime, got {raw!r}") from exc
    if scheduled_for.tzinfo is None:
        raise ValueError(f"{SCHEDULED_FOR_ENV} must carry a timezone")
    return scheduled_for.astimezone(UTC)
