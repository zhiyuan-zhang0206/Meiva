"""Take what a provider bills out of its wire frames, so that no SDK ever parses it.

An SDK decodes usage in the same step as the reply, and a report it cannot convert costs the whole
reply. Each `*_client_for` here derives a client for one call that shares the connections of the
model's own. Where it hands over decoded JSON, it takes the usage and the service receipt out of each
frame, passes on the rest untouched, and gives the parts to that call's `UsageReport`. The report
joins them as each protocol means them and reads them once (`read_usage`).

| Protocol | Usage arrives | How the parts join |
| --- | --- | --- |
| Chat Completions | on the last chunk; Moonshot: on its choice | the last one counts |
| Responses | on the response, in the terminal event | only that one counts |
| Anthropic | on `message_start`, then on `message_delta` | a field of a later one replaces the earlier |
| Gemini | on every chunk, cumulative | the last one counts |

A reading needs an input and an output count that are given and valid. These fields may be absent:

| Field | Meaning when absent | Evidence |
| --- | --- | --- |
| Any total | nothing: it is never read, vendors differ in what it includes | |
| Chat Completions `prompt_tokens_details`, `completion_tokens_details` and their counts | not metered | `openai/types/completion_usage.py`: `Optional` |
| Responses `input_tokens_details`, `output_tokens_details` and their counts | not metered | required in `openai/types/responses/response_usage.py`; DeepSeek's endpoint is not known to send all of them |
| Anthropic cache counts, `cache_creation`, `output_tokens_details` | none | `anthropic/types/usage.py`: `Optional` |
| Anthropic `input_tokens` on `message_delta` | as on `message_start` | `anthropic/types/message_delta_usage.py`: `Optional`, cumulative |
| Gemini `thoughtsTokenCount` or `candidatesTokenCount`, not both | none of that kind | `google/genai/types.py`: "if applicable"; a reply can be all thought or have none |
| Gemini `cachedContentTokenCount`, `toolUsePromptTokenCount` | none | `google/genai/types.py`: `Optional` |

A report is final only when no more of the reply follows it: text, thoughts or tool arguments that
arrive in a later frame than the last report leave the call unpriced, since no count covers them.

The service receipt counts only beside the usage that counts. OpenAI gives `service_tier` on the
response: the one of an opening event is not evidence of what ran, and a final one that is absent or
malformed is no receipt, since the SDK documents no meaning for its absence. Anthropic gives `speed`
in the usage itself, so it joins as the counts do: null is the same as absent (`Optional` in
`anthropic/types/beta/beta_usage.py`), and any other unknown value is no receipt.

`output_tokens` on Anthropic's `message_start` counts a reply that has only begun, so it is left out:
without the final count there is no reading.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Protocol, Self, TypeGuard

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.pricing import Unpriced
from base.lm.usage.reading import ReportedCounts, added, read_usage
from meiva_harness.lm.usage_reading import reading_kwargs

type _Frame = dict[str, object]
# meiva:note
# The events whose usage is a receipt; usage in any other event is removed and not read. "message" is
# a whole Anthropic reply or the one inside `message_start`. Chat Completions and Gemini have one
# kind of frame.
_RESPONSES_RECEIPTS = ("response.completed", "response.incomplete", "response.failed")
_ANTHROPIC_RECEIPTS = ("message", "message_delta")

type _Counts = Callable[[Mapping[str, object]], ReportedCounts]


def _part(usage: Mapping[str, object], group: str, name: str) -> object:
    """`usage[group][name]`, or None when either is absent. A malformed group is returned itself, so
    that it fails the check of the count."""
    details = usage.get(group)
    return details.get(name) if is_object_dict(details) else details


def _chat_counts(usage: Mapping[str, object]) -> ReportedCounts:
    cached = _part(usage, "prompt_tokens_details", "cached_tokens")
    return ReportedCounts(
        tokens_in=usage.get("prompt_tokens"),
        tokens_out=usage.get("completion_tokens"),
        tokens_reasoning=_part(usage, "completion_tokens_details", "reasoning_tokens"),
        # Moonshot gives it beside the other counts.
        cache_read=usage.get("cached_tokens") if cached is None else cached,
        cache_write=_part(usage, "prompt_tokens_details", "cache_write_tokens"),
    )


def _responses_counts(usage: Mapping[str, object]) -> ReportedCounts:
    return ReportedCounts(
        tokens_in=usage.get("input_tokens"),
        tokens_out=usage.get("output_tokens"),
        tokens_reasoning=_part(usage, "output_tokens_details", "reasoning_tokens"),
        cache_read=_part(usage, "input_tokens_details", "cached_tokens"),
        cache_write=_part(usage, "input_tokens_details", "cache_write_tokens"),
    )


def _anthropic_counts(usage: Mapping[str, object]) -> ReportedCounts:
    # meiva:note
    # `input_tokens` leaves out what was read from and written to the cache.
    read = usage.get("cache_read_input_tokens")
    written = usage.get("cache_creation_input_tokens")
    short = _part(usage, "cache_creation", "ephemeral_5m_input_tokens")
    long = _part(usage, "cache_creation", "ephemeral_1h_input_tokens")
    timed = added(0, short, long)
    return ReportedCounts(
        tokens_in=added(usage.get("input_tokens"), read, timed or written),
        tokens_out=usage.get("output_tokens"),
        tokens_reasoning=_part(usage, "output_tokens_details", "thinking_tokens"),
        cache_read=read,
        cache_write_5m=short,
        cache_write_1h=long,
        cache_write=written,
    )


def _gemini_counts(usage: Mapping[str, object]) -> ReportedCounts:
    answer, thoughts = usage.get("candidatesTokenCount"), usage.get("thoughtsTokenCount")
    cached = usage.get("cachedContentTokenCount")
    return ReportedCounts(
        tokens_in=added(usage.get("promptTokenCount"), usage.get("toolUsePromptTokenCount")),
        tokens_out=None if answer is None and thoughts is None else added(0, answer, thoughts),
        tokens_reasoning=thoughts,
        cache_read=0 if cached is None else cached,
    )


@dataclass(frozen=True, slots=True)
class _Billing:
    """What one frame says about billing. `amends`: what it gives replaces what earlier frames gave,
    field by field; otherwise it replaces them as a whole."""

    usage: object
    counts: _Counts
    service: object = None
    amends: bool = False


class UsageReport:
    """The usage report of one model call, put together from its frames."""

    def __init__(self) -> None:
        self._last: _Billing | None = None
        self._outgrown = False

    def add(self, part: _Billing, *, grows: bool = False) -> None:
        """Take in one frame. `grows`: it carries more of the reply."""
        usage, service, last = part.usage, part.service, self._last
        if usage is None:
            self._outgrown = self._outgrown or grows
            return
        self._outgrown = False
        if part.amends and service is None and last:
            service = last.service
        if part.amends and is_object_dict(usage) and last and is_object_dict(last.usage):
            usage = last.usage | {key: value for key, value in usage.items() if value is not None}
        self._last = replace(part, usage=usage, service=service)

    def kwargs(self) -> dict[str, object]:
        """The `additional_kwargs` that keep the reading on the reply; none without a report."""
        if self._last is None:
            return {}
        usage, service = self._last.usage, self._last.service
        if self._outgrown:
            detail = f"the reply went on after its last usage report: {usage!r}"
            return reading_kwargs(Unpriced("no_usage", detail))
        reading = (
            read_usage(usage, self._last.counts(usage))
            if is_object_dict(usage)
            else Unpriced("bad_usage", f"the usage report is not an object: {usage!r}")
        )
        return reading_kwargs(reading, service=service if isinstance(service, str) else None)


def _without(frame: _Frame, *keys: str) -> _Frame:
    return {key: value for key, value in frame.items() if key not in keys}


def _says_more(part: object, *labels: str) -> bool:
    """Whether a part of a reply has content beside its `labels`."""
    return is_object_dict(part) and any(value for key, value in part.items() if key not in labels)


def _kind(frame: _Frame) -> str:
    kind = frame.get("type")
    return kind if isinstance(kind, str) else ""


def _take_response(response: _Frame, report: UsageReport) -> _Frame:
    tier = response.get("service_tier")
    report.add(_Billing(response.get("usage"), _responses_counts, service=tier))
    return _without(response, "usage", "service_tier")


def _take_openai(frame: _Frame, report: UsageReport) -> _Frame:
    if frame.get("object") == "response":
        return _take_response(frame, report)
    if not _kind(frame).startswith("response."):
        return _take_chat(frame, report)
    final = _kind(frame) in _RESPONSES_RECEIPTS
    if not final:
        report.add(_Billing(None, _responses_counts), grows=True)
    response = frame.get("response")
    if not is_object_dict(response):
        return frame
    return {**frame, "response": _take_response(response, report if final else UsageReport())}


def _take_chat(frame: _Frame, report: UsageReport) -> _Frame:
    rest = _without(frame, "usage", "service_tier")
    usage, grows = frame.get("usage"), False
    choices = frame.get("choices")
    if is_object_list(choices):
        for choice in choices:
            if is_object_dict(choice):
                grows = grows or _says_more(choice.get("delta"), "role")
                usage = choice.get("usage") if usage is None else usage
        rest["choices"] = [
            _without(choice, "usage") if is_object_dict(choice) else choice for choice in choices
        ]
    billing = _Billing(usage, _chat_counts, service=frame.get("service_tier"))
    report.add(billing, grows=grows)
    return rest


def _take_anthropic(frame: _Frame, report: UsageReport) -> _Frame:
    message = frame.get("message")
    if is_object_dict(message):
        begun = message.get("usage")
        if is_object_dict(begun):
            message = {**message, "usage": _without(begun, "output_tokens")}
        return {**frame, "message": _take_anthropic(message, report)}
    usage = frame.get("usage")
    if _kind(frame) not in _ANTHROPIC_RECEIPTS:
        usage = None
    speed = usage.get("speed") if is_object_dict(usage) else None
    report.add(
        _Billing(usage, _anthropic_counts, service=speed, amends=True),
        grows=_kind(frame) in ("content_block_start", "content_block_delta"),
    )
    return _without(frame, "usage")


_DECODE = "_process_response_data"


class _Decode(Protocol):
    def __call__(self, *, data: object, cast_to: object, response: object) -> object: ...


def _is_decode(fn: object) -> TypeGuard[_Decode]:
    return callable(fn)


class _SdkClient(Protocol):
    """What the clients of the OpenAI and Anthropic SDKs share."""

    def with_options(self) -> Self: ...


def _client_for[ClientT: _SdkClient](
    client: ClientT, report: UsageReport, take: Callable[[_Frame, UsageReport], _Frame]
) -> ClientT:
    derived = client.with_options()
    decode = object_of(getattr, derived, _DECODE)
    if not _is_decode(decode):
        raise TypeError(f"{type(client).__name__}.{_DECODE} is not callable")

    def decode_rest(*, data: object, cast_to: object, response: object) -> object:
        rest = take(data, report) if is_object_dict(data) else data
        return decode(data=rest, cast_to=cast_to, response=response)

    setattr(derived, _DECODE, decode_rest)
    return derived


def openai_client_for[ClientT: _SdkClient](client: ClientT, report: UsageReport) -> ClientT:
    return _client_for(client, report, _take_openai)


def anthropic_client_for[ClientT: _SdkClient](client: ClientT, report: UsageReport) -> ClientT:
    return _client_for(client, report, _take_anthropic)


class _HasBody(Protocol):
    body: str | None


class _GeminiApi(Protocol):
    """What the SDK's `Models` and `AsyncModels` use of an API client."""

    vertexai: bool | None

    @property
    def _verify_response(self) -> Callable[..., None]: ...
    @property
    def request(self) -> Callable[..., _HasBody]: ...
    @property
    def async_request(self) -> Callable[..., Awaitable[_HasBody]]: ...
    @property
    def request_streamed(self) -> Callable[..., Iterator[_HasBody]]: ...
    @property
    def async_request_streamed(self) -> Callable[..., Awaitable[AsyncIterator[_HasBody]]]: ...


def _gemini_says_more(payload: _Frame) -> bool:
    candidates, says_more = payload.get("candidates"), False
    for candidate in candidates if is_object_list(candidates) else ():
        content = candidate.get("content") if is_object_dict(candidate) else None
        parts = content.get("parts") if is_object_dict(content) else None
        if is_object_list(parts):
            says_more |= any(_says_more(part, "thought", "thoughtSignature") for part in parts)
    return says_more


class ReportingGeminiApi:
    """`api` for one call: its responses come without usage, which goes to `report`."""

    def __init__(self, api: _GeminiApi, report: UsageReport) -> None:
        self._api = api
        self._report = report
        self.vertexai = api.vertexai
        self._verify_response = api._verify_response

    def _take(self, response: _HasBody) -> _HasBody:
        payload = object_of(json.loads, response.body) if response.body else None
        if is_object_dict(payload):
            usage = _Billing(payload.get("usageMetadata"), _gemini_counts)
            self._report.add(usage, grows=_gemini_says_more(payload))
            response.body = json.dumps(_without(payload, "usageMetadata"))
        return response

    def request(self, *args: object, **kwargs: object) -> _HasBody:
        return self._take(self._api.request(*args, **kwargs))

    async def async_request(self, *args: object, **kwargs: object) -> _HasBody:
        return self._take(await self._api.async_request(*args, **kwargs))

    def request_streamed(self, *args: object, **kwargs: object) -> Iterator[_HasBody]:
        return map(self._take, self._api.request_streamed(*args, **kwargs))

    async def async_request_streamed(
        self, *args: object, **kwargs: object
    ) -> AsyncIterator[_HasBody]:
        stream = await self._api.async_request_streamed(*args, **kwargs)
        return (self._take(response) async for response in stream)
