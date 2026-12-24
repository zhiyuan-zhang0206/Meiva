"""The checked token counts of a stored reply: the one way to read `usage_metadata`."""

from collections.abc import Mapping

from langchain_core.messages import AIMessage

from base.host.boundary.json_values import is_object_dict
from base.lm.pricing import Unpriced
from base.lm.usage.reading import ReportedCounts, UsageReading, added, read_usage


def _tiered(details: Mapping[str, object], kind: str) -> object:
    # meiva:note
    # OpenAI puts the service tier before the key ("priority_cache_read"). None when the provider
    # does not report the kind at all.
    values = [value for key, value in details.items() if key == kind or key.endswith(f"_{kind}")]
    if not values:
        return None
    # A malformed value must reach the check, so it is not dropped here.
    total = added(0, *values)
    return values if total is None else total


def usage_of(message: AIMessage) -> UsageReading | Unpriced:
    usage: Mapping[str, object] = {**(message.usage_metadata or {})}
    if not usage:
        return Unpriced("no_usage", "the provider reported no usage")
    into, out = (
        details if is_object_dict(details := usage.get(key)) else {}
        for key in ("input_token_details", "output_token_details")
    )
    return read_usage(
        usage,
        ReportedCounts(
            tokens_in=usage.get("input_tokens"),
            tokens_out=usage.get("output_tokens"),
            tokens_reasoning=_tiered(out, "reasoning") or out.get("reasoning_tokens"),
            cache_read=_tiered(into, "cache_read"),
            cache_write_5m=into.get("ephemeral_5m_input_tokens"),
            cache_write_1h=into.get("ephemeral_1h_input_tokens"),
            cache_write=_tiered(into, "cache_creation"),
        ),
    )
