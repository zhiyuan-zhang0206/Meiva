# meiva:note
# Accounts for one decision call: its usage goes to the recorder, and one `llm_usage` row to the log,
# with the field names every LLM call's row uses (`meiva_harness/lm/usage/`). A decision model bills input only and generates no output.
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.lm.pricing import PriceBook, Unpriced, quote
from base.lm.usage.recording import CallRecorder
from base.lm.usage.unpriced import unpriced_fields, warn_unpriced
from base.log import logger
from base.telemetry import ambient_agent_id


def log_decision_usage(
    model: str,
    input_tokens: int | Unpriced,
    *,
    latency_ms: float,
    usage_kind: str,
    source: str | None,
    for_agent_id: UUID | None,
    prices: PriceBook,
    recorder: CallRecorder | None,
    now: datetime,
) -> None:
    if isinstance(input_tokens, Unpriced):
        tokens_in, priced = 0, input_tokens
    else:
        tokens_in, priced = input_tokens, quote(model, input_tokens, 0, at=now, prices=prices)
    if isinstance(priced, Unpriced):
        warn_unpriced(model, priced, agent_id=for_agent_id)
    fields: dict[str, object] = (
        unpriced_fields(priced)
        if isinstance(priced, Unpriced)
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
        in_total=tokens_in,
        out_total=0,
        reasoning=0,
        calls=1,
        latency_ms=latency_ms,
        usage_kind=usage_kind,
        attribution=attribution,
        **fields,
    )
    if recorder is not None:
        recorder.record(
            CallUsage(
                call_id=recorder.new_call_id(),
                inbox_id=None,
                occurred_at=now,
                model=model,
                tokens_in=tokens_in,
                tokens_out=0,
                tokens_reasoning=0,
                cache_read=None,
                cache_write_5m=0,
                cache_write_1h=0,
                cache_write_30m=0,
                cost_usd=None if isinstance(priced, Unpriced) else priced.cost_usd,
            )
        )
