# meiva:note
# The `llm_usage` log row of one decision call, with the field names every LLM call's row uses
# (`meiva_harness/lm/usage/`). A decision model bills input only and generates no output.
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from base.lm.pricing import PriceBook, quote
from base.log import logger
from base.telemetry import ambient_agent_id


def log_decision_usage(
    model: str,
    input_tokens: int,
    *,
    latency_ms: float,
    usage_kind: str,
    source: str | None,
    for_agent_id: UUID | None,
    prices: PriceBook,
    now: datetime,
) -> None:
    priced = quote(model, input_tokens, 0, at=now, prices=prices)
    fields: dict[str, object] = (
        {"unpriced": 1}
        if priced is None
        else {
            "cost_usd": priced.cost_usd,
            "price_miss": priced.rates.cache_miss,
            "price_hit": priced.rates.cache_hit,
            "price_out": priced.rates.output,
        }
    )
    if source is not None:
        fields.update(source=source, transport_source="system")
    if for_agent_id is not None:
        attribution = "caller"
    else:
        attribution = "process" if ambient_agent_id() is not None else "unattributed"
    usage_logger = logger if for_agent_id is None else logger.bind(agent_id=for_agent_id)
    usage_logger.info(
        "[llm usage] in={in_total}  out={out_total} reason={reasoning}",
        event="llm_usage",
        model=model,
        in_total=input_tokens,
        out_total=0,
        reasoning=0,
        calls=1,
        latency_ms=latency_ms,
        usage_kind=usage_kind,
        attribution=attribution,
        **fields,
    )
