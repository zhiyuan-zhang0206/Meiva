"""The token counts of a model reply: where they are kept on the message, and the one way to read them.

The chat models of this repository take a provider's usage report out of the wire frames before the
SDK sees them (`compat/provider_sdks/usage_frames.py`), read it once and keep the result on the
reply. LangChain's `usage_metadata` stays empty; nothing reads it.
"""

from dataclasses import asdict

from langchain_core.messages import AIMessage
from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict
from base.lm.pricing import Unpriced
from base.lm.usage.reading import UsageReading
from meiva_harness.lm.content import message_addl_kwargs

USAGE_READING_KEY = "meiva_usage_reading"

_READING = TypeAdapter(UsageReading)
_UNPRICED = TypeAdapter(Unpriced)


def reading_kwargs(
    reading: UsageReading | Unpriced, *, service: str | None = None
) -> dict[str, object]:
    """The `additional_kwargs` of a reply with this reading. `service` is the provider's receipt for
    the service that ran the call, where it gives one."""
    kind = "unpriced" if isinstance(reading, Unpriced) else "counts"
    return {USAGE_READING_KEY: {kind: asdict(reading), "service": service}}


def usage_record(message: AIMessage) -> dict[str, object] | None:
    record = message_addl_kwargs(message).get(USAGE_READING_KEY)
    return record if is_object_dict(record) else None


def usage_of(message: AIMessage) -> UsageReading | Unpriced:
    record = usage_record(message)
    if record is None:
        return Unpriced("no_usage", "the provider reported no usage")
    if "counts" in record:
        return _READING.validate_python(record["counts"])
    return _UNPRICED.validate_python(record["unpriced"])


def service_of(message: AIMessage) -> str | None:
    service = (usage_record(message) or {}).get("service")
    return service if isinstance(service, str) else None
