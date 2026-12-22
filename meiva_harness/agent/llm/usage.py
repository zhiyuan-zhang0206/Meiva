"""Main-conversation compatibility facade for canonical LLM usage accounting."""

from datetime import datetime
from uuid import UUID

from langchain_core.messages import AIMessage

from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.usage import UsageOptions, log_usage_from_message


def log_llm_usage(
    msg: AIMessage,
    model: str,
    *,
    agent_id: UUID | None,
    catalog: ModelCatalog,
    now: datetime,
    latency_ms: float | None = None,
    decode_ms: float | None = None,
    priced_at: datetime | None = None,
    usage_kind: str = "agent",
) -> tuple[int, float] | None:
    """Log LangChain-standardized usage for one completed agent LLM call.

    `agent_id` is required accounting identity supplied by the completed turn.
    """
    if agent_id is None:
        raise ValueError("agent LLM usage requires an explicit agent id")
    return log_usage_from_message(
        msg,
        model,
        catalog=catalog,
        usage_kind=usage_kind,
        now=now,
        options=UsageOptions(
            latency_ms=latency_ms,
            decode_ms=decode_ms,
            priced_at=priced_at,
            for_agent_id=agent_id,
            stamp_message=True,
        ),
    )
