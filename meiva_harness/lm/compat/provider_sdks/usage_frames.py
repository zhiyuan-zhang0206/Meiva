"""Keep a provider's usage report apart from the reply it arrives with.

Every SDK decodes usage in the same step as the reply, so a count of the wrong type raises out of
the conversion and takes a finished answer with it. The functions here sit on the step where an SDK
hands over decoded JSON. Usage that is malformed, lacks its input or output count or contradicts itself is logged as the provider sent it
and replaced by `_UNREADABLE`, which every SDK converts and no reader accepts as a count
(`token_count`). The reply is then complete and its call is unpriced (`bad_usage`). Nothing else in
the payload is touched: a malformed reply still fails.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Protocol, TypeGuard, runtime_checkable

from base.host.boundary.json_values import is_object_dict, is_object_list, token_count
from base.host.boundary.untyped import object_of
from base.log import logger

# meiva:note
# LangChain adds up the usage of a stream's chunks. This is far below any real count, so a sum that
# includes it stays negative and cannot turn back into a plausible number.
_UNREADABLE = -(2**53)

_UNREADABLE_USAGE: dict[str, object] = {
    "prompt_tokens": _UNREADABLE,
    "completion_tokens": _UNREADABLE,
    "input_tokens": _UNREADABLE,
    "output_tokens": _UNREADABLE,
}
# meiva:note
# langchain-google-genai drops usage whose counts do not add up to more than zero, so the total
# outweighs the prompt count.
_UNREADABLE_GEMINI_USAGE: dict[str, object] = {
    "promptTokenCount": _UNREADABLE,
    "totalTokenCount": 1 - _UNREADABLE,
}

_DECODE = "_process_response_data"


class _Decode(Protocol):
    def __call__(self, *, data: object, cast_to: object, response: object) -> object: ...


class _HasBody(Protocol):
    body: str | None


def _is_decode(fn: object) -> TypeGuard[_Decode]:
    return callable(fn)


def _counts_readable(usage: dict[str, object]) -> bool:
    for key, value in usage.items():
        if value is None:
            continue
        if key.endswith(("_tokens", "okenCount")):
            if token_count(value) is None:
                return False
        elif key.endswith("_details") or key == "cache_creation":
            if not is_object_dict(value) or not _counts_readable(value):
                return False
        elif key.endswith("TokensDetails") and not (
            is_object_list(value)
            and all(is_object_dict(item) and _counts_readable(item) for item in value)
        ):
            return False
    return True


def _first(usage: dict[str, object], *keys: str) -> int | None:
    return next((count for key in keys if (count := token_count(usage.get(key))) is not None), None)


def _readable(usage: object) -> bool:
    # meiva:note
    # What the SDKs hide has to be seen here: they read an absent input or output count as zero,
    # and langchain-anthropic drops the total of cache writes when their lifetimes are given.
    if not is_object_dict(usage) or not _counts_readable(usage):
        return False
    into = _first(usage, "input_tokens", "prompt_tokens")
    out = _first(usage, "output_tokens", "completion_tokens")
    if into is None or out is None or _first(usage, "total_tokens") not in (None, into + out):
        return False
    lifetimes = usage.get("cache_creation")
    timed = sum(
        token_count(count) or 0
        for count in (lifetimes.values() if is_object_dict(lifetimes) else ())
    )
    return not timed or _first(usage, "cache_creation_input_tokens") in (None, 0, timed)


def _readable_gemini(usage: object) -> bool:
    if not is_object_dict(usage) or not _counts_readable(usage):
        return False
    prompt = _first(usage, "promptTokenCount")
    if prompt is None:
        return False
    parts = ("candidatesTokenCount", "thoughtsTokenCount", "toolUsePromptTokenCount")
    counted = prompt + sum(_first(usage, part) or 0 for part in parts)
    return _first(usage, "totalTokenCount") in (None, counted)


def _warn(usage: object) -> None:
    logger.warning(
        "[llm usage] the provider's usage cannot be read as token counts: {usage!r}",
        event="llm_usage_unreadable",
        usage=usage,
    )


def mark_unreadable_usage(payload: object) -> object:
    """`payload`, one decoded OpenAI or Anthropic response or stream event, with its usage either
    readable or marked. Usage sits on the payload, on the `response` or `message` an event wraps, or
    on a choice (Moonshot)."""
    if not is_object_dict(payload):
        return payload
    marked = dict(payload)
    if marked.get("usage") is not None and not _readable(marked["usage"]):
        _warn(marked["usage"])
        marked["usage"] = _UNREADABLE_USAGE
    for key in ("response", "message"):
        if is_object_dict(marked.get(key)):
            marked[key] = mark_unreadable_usage(marked[key])
    choices = marked.get("choices")
    if is_object_list(choices):
        marked["choices"] = [mark_unreadable_usage(choice) for choice in choices]
    return marked


def _mark_gemini_body(response: _HasBody) -> _HasBody:
    payload = object_of(json.loads, response.body) if response.body else None
    if is_object_dict(payload):
        usage = payload.get("usageMetadata")
        if usage is not None and not _readable_gemini(usage):
            _warn(usage)
            response.body = json.dumps({**payload, "usageMetadata": _UNREADABLE_GEMINI_USAGE})
    return response


def keep_usage_apart[ClientT](client: ClientT) -> ClientT:
    """Mark unreadable usage in everything this OpenAI or Anthropic SDK client decodes."""
    decode = object_of(getattr, client, _DECODE)
    if not _is_decode(decode):
        raise TypeError(f"{type(client).__name__}.{_DECODE} is not callable")

    def decode_marked(*, data: object, cast_to: object, response: object) -> object:
        return decode(data=mark_unreadable_usage(data), cast_to=cast_to, response=response)

    setattr(client, _DECODE, decode_marked)
    return client


class _OpenAIModel(Protocol):
    root_client: object
    root_async_client: object


def openai_usage_apart[ModelT: _OpenAIModel](model: ModelT) -> ModelT:
    """Apply `keep_usage_apart` to both clients of a LangChain OpenAI-protocol model."""
    for client in (model.root_client, model.root_async_client):
        if client is not None:
            keep_usage_apart(client)
    return model


@runtime_checkable
class _GeminiApi(Protocol):
    request: Callable[..., _HasBody]
    async_request: Callable[..., Awaitable[_HasBody]]
    request_streamed: Callable[..., Iterator[_HasBody]]
    async_request_streamed: Callable[..., Awaitable[AsyncIterator[_HasBody]]]


def gemini_usage_apart(api: object) -> None:
    """Mark unreadable usage in every response body this Gemini API client returns, before the SDK
    validates the whole response at once."""
    if not isinstance(api, _GeminiApi):
        raise TypeError(f"{type(api).__name__} is not a Gemini API client")
    request, async_request = api.request, api.async_request
    request_streamed, async_request_streamed = api.request_streamed, api.async_request_streamed

    def marked(*args: object, **kwargs: object) -> _HasBody:
        return _mark_gemini_body(request(*args, **kwargs))

    async def async_marked(*args: object, **kwargs: object) -> _HasBody:
        return _mark_gemini_body(await async_request(*args, **kwargs))

    def marked_stream(*args: object, **kwargs: object) -> Iterator[_HasBody]:
        for response in request_streamed(*args, **kwargs):
            yield _mark_gemini_body(response)

    async def async_marked_stream(*args: object, **kwargs: object) -> AsyncIterator[_HasBody]:
        stream = await async_request_streamed(*args, **kwargs)

        async def bodies() -> AsyncIterator[_HasBody]:
            async for response in stream:
                yield _mark_gemini_body(response)

        return bodies()

    api.request, api.async_request = marked, async_marked
    api.request_streamed, api.async_request_streamed = marked_stream, async_marked_stream
