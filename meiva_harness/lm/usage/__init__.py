# meiva:note
# Usage accounting of completed chat model calls: each is priced, given to the catalog's
# recorder and written to the log once.
# meiva:link meiva_harness/lm/usage/README.md

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from langchain_core.messages import AIMessage
from loguru import logger

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.lm.pricing import CacheTokens, CostQuote, Unpriced, quote
from base.lm.pricing.cache_writes import default_write_ttl
from base.lm.usage.reading import NO_READING, UsageReading
from base.lm.usage.unpriced import unpriced_fields, warn_unpriced
from base.telemetry import ambient_agent_id
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.catalog.provider_contract import InferenceSpeed
from meiva_harness.lm.content import message_addl_kwargs
from meiva_harness.lm.usage_reading import service_of, usage_of, usage_record


def usage_model(msg: AIMessage, requested_model: str, *, catalog: ModelCatalog) -> str | Unpriced:
    # meiva:note
    # Resolve the billable Meiva ID from a Fast call's actual service receipt.
    #
    # Preserve the requested ID for ordinary services. An explicit standard downgrade uses the
    # standard ID; a missing or unknown Fast receipt leaves the call unpriced rather than
    # fabricating premium consumption.
    spec = catalog.models.get(requested_model)
    if spec is None or spec.fast_of is None:
        return requested_model
    binding = next(
        b for prefix, b in catalog.bindings.items() if requested_model.startswith(prefix)
    )
    speed = None if binding.served_speed is None else binding.served_speed(service_of(msg))
    if speed is None:
        return Unpriced(
            "unknown_service",
            f"no receipt of the service that ran the Fast call: {service_of(msg)!r}",
        )
    return requested_model if speed == InferenceSpeed.FAST else spec.fast_of


def _default_cache_write_ttl(model: str, *, catalog: ModelCatalog) -> Literal["5m", "30m"]:
    return default_write_ttl(vendor_of_model(model, catalog=catalog))


@dataclass(frozen=True, slots=True)
class UsageOptions:
    latency_ms: float | None = None
    decode_ms: float | None = None
    priced_at: datetime | None = None
    source: str | None = None
    for_agent_id: UUID | None = None
    attribution: str | None = None
    stamp_message: bool = False

    @classmethod
    def metered(cls, latency_ms: float | None) -> UsageOptions:
        agent_id = ambient_agent_id()
        return cls(
            latency_ms=latency_ms,
            for_agent_id=agent_id,
            attribution="process" if agent_id is not None else "unattributed",
            stamp_message=True,
        )


_DEFAULT_USAGE_OPTIONS = UsageOptions()


def log_usage_from_message(
    msg: AIMessage,
    model: str,
    *,
    usage_kind: str = "agent",
    options: UsageOptions = _DEFAULT_USAGE_OPTIONS,
    catalog: ModelCatalog,
    now: datetime,
) -> None:
    # meiva:note
    # Book and log one completed call, priced or explicitly unpriced. The answer is paid for, so
    # nothing the provider reported about it raises here.
    #
    # `options.stamp_message` also writes the logged figures onto `msg.additional_kwargs["meiva_usage"]`
    # (`MeivaUsage`): the one `quote` result feeds the event and the message alike.

    # meiva:note
    # A message carries at most one usage record: the direct-call meter stamps `meiva_usage`
    # before a caller that also accounts for the call gets to log it.
    # meiva:link meiva_harness/lm/usage/README.md
    if not _accountable(msg):
        return
    from meiva_harness.lm.reasoning import reasoning_tokens

    served = usage_model(msg, model, catalog=catalog)
    record = _log_usage(
        _UsageEvent(
            model=model if isinstance(served, Unpriced) else served,
            requested_model=model,
            usage=usage_of(msg),
            cache_ttl=_default_cache_write_ttl(model, catalog=catalog),
            unknown_service=served if isinstance(served, Unpriced) else None,
            report=usage_record(msg),
            reasoning=reasoning_tokens(msg),
            usage_kind=usage_kind,
            options=options,
            catalog=catalog,
            now=now,
        )
    )
    if options.stamp_message:
        message_addl_kwargs(msg)["meiva_usage"] = record


def _accountable(msg: AIMessage) -> bool:
    return isinstance(msg, AIMessage) and message_addl_kwargs(msg).get("meiva_usage") is None


def _attribution(for_agent_id: UUID | None) -> str:
    if for_agent_id is not None:
        return "caller"
    return "process" if ambient_agent_id() is not None else "unattributed"


def _price_snapshot(priced: CostQuote) -> dict[str, float]:
    return {
        "cost_usd": priced.cost_usd,
        "price_miss": priced.rates.cache_miss,
        "price_hit": priced.rates.cache_hit,
        "price_out": priced.rates.output,
        **{
            key: value
            for key, value in (
                ("price_write_5m", priced.rates.cache_write_5m),
                ("price_write_1h", priced.rates.cache_write_1h),
                ("price_write_30m", priced.rates.cache_write_30m),
            )
            if value is not None
        },
    }


def _cache_usage(usage: UsageReading, cache: CacheTokens) -> tuple[dict[str, int], str]:
    # meiva:note
    # Only measured cache counts enter events or their human-readable usage line.
    fields: dict[str, int] = {}
    text = ""
    if usage.cache_read is not None:
        fields["cache_read"] = usage.cache_read
        text = f" cached={usage.cache_read}"
        if usage.tokens_in:
            text += f" ({usage.cache_read / usage.tokens_in * 100:.0f}%)"
    if usage.cache_read is not None or cache.write_5m or cache.write_1h or cache.write_30m:
        fields.update(cache_write_5m=cache.write_5m, cache_write_1h=cache.write_1h)
    if cache.write_30m:
        fields["cache_write_30m"] = cache.write_30m
    return fields, text


@dataclass(frozen=True, slots=True)
class _UsageEvent:
    model: str
    requested_model: str
    usage: UsageReading | Unpriced
    cache_ttl: Literal["5m", "30m"]
    unknown_service: Unpriced | None
    report: object
    reasoning: int
    usage_kind: str
    options: UsageOptions
    catalog: ModelCatalog
    now: datetime


def _price(event: _UsageEvent) -> CostQuote | Unpriced:
    usage = event.usage
    if isinstance(usage, Unpriced):
        return usage
    return event.unknown_service or quote(
        event.model,
        usage.tokens_in,
        usage.tokens_out,
        usage.cache_tokens(event.cache_ttl),
        at=event.options.priced_at or _utc_usage_time(event.now),
        prices=event.catalog.prices,
    )


def _log_usage(event: _UsageEvent) -> dict[str, object]:
    # meiva:note
    # Book and log one call, and return the one figure set the event and the message carry.
    options = event.options
    usage = NO_READING if isinstance(event.usage, Unpriced) else event.usage
    cache_fields, cache_text = _cache_usage(usage, usage.cache_tokens(event.cache_ttl))
    reason_pct = f" ({event.reasoning / usage.tokens_out * 100:.0f}%)" if usage.tokens_out else ""
    priced = _price(event)
    record: dict[str, object] = {
        "model": event.model,
        "in_total": usage.tokens_in,
        "out_total": usage.tokens_out,
        **cache_fields,
        "reasoning": event.reasoning,
        **(unpriced_fields(priced) if isinstance(priced, Unpriced) else _price_snapshot(priced)),
        "attribution": options.attribution or _attribution(options.for_agent_id),
    }
    recorder = event.catalog.recorder
    if recorder is not None:
        recorder.record(_call_usage(event, usage, priced, recorder.new_call_id()))
    if isinstance(priced, Unpriced):
        warn_unpriced(event.model, priced, usage=event.report, agent_id=options.for_agent_id)
    _emit_usage_observation(event, record, cache_text, reason_pct)
    return record


def _emit_usage_observation(
    event: _UsageEvent,
    record: dict[str, object],
    cache_text: str,
    reason_pct: str,
) -> None:
    usage_logger = (
        logger.bind(agent_id=event.options.for_agent_id)
        if event.options.for_agent_id is not None
        else logger
    )
    usage_logger.info(
        "[llm usage] in={in_total}" + cache_text + "  "
        "out={out_total} reason={reasoning}{reason_pct}",
        event="llm_usage",
        calls=1,
        reason_pct=reason_pct,
        latency_ms=event.options.latency_ms,
        decode_ms=event.options.decode_ms,
        usage_kind=event.usage_kind,
        **_optional_fields(event),
        **record,
    )


def _utc_usage_time(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _call_usage(
    event: _UsageEvent, usage: UsageReading, priced: CostQuote | Unpriced, call_id: str
) -> CallUsage:
    cache = usage.cache_tokens(event.cache_ttl)
    return CallUsage(
        call_id=call_id,
        inbox_id=None,
        occurred_at=_utc_usage_time(event.now),
        model=event.model,
        tokens_in=usage.tokens_in,
        tokens_out=usage.tokens_out,
        tokens_reasoning=event.reasoning,
        cache_read=usage.cache_read,
        cache_write_5m=cache.write_5m,
        cache_write_1h=cache.write_1h,
        cache_write_30m=cache.write_30m,
        cost_usd=None if isinstance(priced, Unpriced) else priced.cost_usd,
    )


# meiva:note
# The `llm_usage` fields beside the figures: the model the call asked for, and, when it has one, the source that stands for a
# shared text caller or an external harness (with the transport provenance).
def _optional_fields(event: _UsageEvent) -> dict[str, object]:
    fields: dict[str, object] = {"requested_model": event.requested_model}
    if event.options.source is not None:
        fields.update(source=event.options.source, transport_source="system")
    return fields


_CORE_VENDOR_PREFIXES: tuple[tuple[str, str], ...] = ()


def _is_qwen_family(model: str) -> bool:
    # meiva:note
    # Alibaba family ids nest directly after the stem (``qwen3.8-max``), so a bare ``qwen-`` prefix
    # would miss them. Require a digit after the stem (or an exact ``qwen`` id) so a non-Alibaba
    # ``qwenfoo-*`` id cannot be mis-attributed; plugin registration already rejects such prefixes,
    # this is a second guard.
    return model == "qwen" or (model.startswith("qwen") and len(model) > 4 and model[4].isdigit())


def vendor_of_model(model: str, *, catalog: ModelCatalog) -> str | None:
    # meiva:note
    # Return the registered manufacturer for ``model``, if one is known.
    for prefix, vendor in _CORE_VENDOR_PREFIXES:
        if model.startswith(prefix):
            return vendor
    if _is_qwen_family(model):
        return "alibaba"

    for prefix, binding in catalog.bindings.items():
        if model.startswith(prefix):
            return binding.display_name.lower()
    return None
