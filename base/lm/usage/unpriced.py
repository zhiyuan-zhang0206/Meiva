"""How an unpriced call shows: the fields its usage row carries, and one warning."""

from uuid import UUID

from base.lm.pricing import Unpriced
from base.log import logger


def unpriced_fields(unpriced: Unpriced) -> dict[str, object]:
    return {"unpriced": 1, "unpriced_cause": unpriced.cause}


def warn_unpriced(
    model: str,
    unpriced: Unpriced,
    *,
    usage: object = None,
    calls: int = 1,
    agent_id: UUID | None = None,
) -> None:
    """Say why `calls` calls of `model` have no cost. `usage` is what the provider reported."""
    bound = logger if agent_id is None else logger.bind(agent_id=agent_id)
    bound.warning(
        "[llm usage] {calls} call(s) of {model!r} unpriced ({cause}): {detail}",
        event="llm_usage_unpriced",
        model=model,
        cause=unpriced.cause,
        detail=unpriced.detail,
        calls=calls,
        usage=usage,
    )
