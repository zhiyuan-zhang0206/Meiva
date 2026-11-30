"""Main-conversation compatibility facade for canonical LLM usage accounting."""

from datetime import datetime

from langchain_core.messages import AIMessage

from base.api_contracts.usage import (
    CaptureUsageBooking,
    UsageLedgerEntry,
    provider_call_id,
    provider_request_id,
)
from base.host.boundary.json_values import is_object_dict
from base.lm.catalog import ModelCatalog
from base.lm.content import message_addl_kwargs
from base.lm.pricing.usage_snapshot import UsagePricing
from base.lm.usage import UsageOptions, log_usage_from_message, usage_model, vendor_of_model
from base.lm.usage.receipt import encode_receipt


def log_llm_usage(
    msg: AIMessage,
    model: str,
    *,
    agent_id: int | None,
    catalog: ModelCatalog,
    now: datetime,
    latency_ms: float | None = None,
    decode_ms: float | None = None,
    priced_at: datetime | None = None,
    usage_kind: str = "agent",
    usage_scope: tuple[str, int] | None = None,
) -> tuple[int, float] | None:
    """Log LangChain-standardized usage for one completed agent LLM call.

    `agent_id` is required accounting identity supplied by the completed turn.
    """
    if agent_id is None:
        raise ValueError("agent LLM usage requires an explicit agent id")
    already_metered = message_addl_kwargs(msg).get("meiva_usage") is not None
    captured: list[UsageLedgerEntry] = []
    logged = log_usage_from_message(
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
            capture_booking=CaptureUsageBooking(captured.append)
            if usage_scope is not None
            else None,
        ),
    )
    if usage_scope is not None:
        lease_id, turn = usage_scope
        entry = captured[0] if captured else None
        pricing = (
            _recovery_pricing(msg, model, catalog, now, priced_at or now)
            if entry is None and not already_metered
            else None
        )
        message_addl_kwargs(msg)["meiva_usage_evidence"] = {
            "lease_id": lease_id,
            "turn": turn,
            "business_key": entry.call_id if entry else _provider_usage_key(msg, model, catalog),
            "model": entry.model if entry else model,
            "payload": encode_receipt(entry).decode() if entry else None,
            "pricing": pricing,
        }
    return logged


def _recovery_pricing(
    msg: AIMessage, model: str, catalog: ModelCatalog, now: datetime, priced_at: datetime
) -> str | None:
    ledger = catalog.usage_ledger() if catalog.usage_ledger is not None else None
    if ledger is None:
        return None
    priced_model = (
        usage_model(msg, model, catalog=catalog) if msg.usage_metadata is not None else model
    )
    return UsagePricing.capture(priced_model, catalog.prices, ledger, now, priced_at).encode()


def _provider_usage_key(msg: AIMessage, model: str, catalog: ModelCatalog) -> str | None:
    stamp = message_addl_kwargs(msg).get("meiva_usage")
    if is_object_dict(stamp):
        original = stamp.get("call_id")
        if isinstance(original, str) and original:
            return original
    request_id = provider_request_id(msg.response_metadata)
    if request_id is None:
        return None
    return provider_call_id(vendor_of_model(model, catalog=catalog) or model, request_id)
