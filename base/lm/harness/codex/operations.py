from __future__ import annotations

from collections.abc import Awaitable, Callable

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.codex.frames import JsonObject, JsonRpcError, RequestParams
from base.lm.harness.events import ContextUsage

type RequestCall = Callable[[str, RequestParams], Awaitable[JsonObject]]

# meiva:note
# The app-server operations outside a turn: asking the thread to compact and mapping its token
# usage notification into the shared `ContextUsage` reading. The request shape is verified in
# the 0.166.0 schema; an unknown method reports that minimum version.
# meiva:link base/lm/harness/codex/docs/codex.md


def compact_request(thread_id: str) -> tuple[str, JsonObject]:
    return ("thread/compact/start", {"threadId": thread_id})


async def compact_thread(call: RequestCall, thread_id: str) -> None:
    try:
        _ = await call(*compact_request(thread_id))
    except JsonRpcError as exc:
        if exc.code == -32601:
            raise RuntimeError(
                "Codex context compaction requires codex app-server 0.166.0 or later"
            ) from exc
        raise


def _as_object(value: object) -> dict[str, object]:
    return value if is_object_dict(value) else {}


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def context_usage_from(params: RequestParams, *, turn_id: str | None = None) -> ContextUsage | None:
    token_usage = _as_object(params.get("tokenUsage"))
    last = _as_object(token_usage.get("last"))
    used = _as_int(last.get("totalTokens"))
    if used is None or used < 0:
        return None
    window = _as_int(token_usage.get("modelContextWindow"))
    return ContextUsage(
        used_tokens=used,
        window_tokens=window if window is not None and window > 0 else None,
        turn_id=turn_id,
    )
