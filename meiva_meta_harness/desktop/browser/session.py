"""CDP helpers over the managed Chrome's debugging port.

The HTTP endpoints (`/json/version` and friends), the browser-level websocket URL, one
request/answer call on an open websocket, and `Runtime.evaluate` in an attached session. Tab
groups, auto-pin and session restore drive Chrome through these.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator, Mapping
from typing import NotRequired, TypedDict

import httpx
from pydantic import TypeAdapter
from websockets.asyncio.client import ClientConnection

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

# meiva:note
# CDP endpoint timeouts: Chrome is local, so these only bound a wedged browser.
_HTTP_TIMEOUT_S = 5.0
_WS_TIMEOUT_S = 10.0


# meiva:note
# What this module and its callers read of the CDP answers. Members they do not read are ignored.
class BrowserVersion(TypedDict):
    webSocketDebuggerUrl: str


class Extension(TypedDict):
    id: str
    name: NotRequired[str]
    path: NotRequired[str]


class ExtensionList(TypedDict):
    extensions: list[Extension]


class TargetInfo(TypedDict):
    targetId: str
    type: str
    url: str


class TargetList(TypedDict):
    targetInfos: list[TargetInfo]


class LoadedExtension(TypedDict):
    id: str


class AttachedTarget(TypedDict):
    sessionId: str


class CreatedTarget(TypedDict):
    targetId: str


class _RemoteValue(TypedDict):
    value: NotRequired[object]


class _ExceptionText(TypedDict):
    description: NotRequired[str]


class _ExceptionDetails(TypedDict):
    text: NotRequired[str]
    exception: NotRequired[_ExceptionText]


class Evaluated(TypedDict):
    result: _RemoteValue
    exceptionDetails: NotRequired[_ExceptionDetails]


BROWSER_VERSION = TypeAdapter(BrowserVersion)
EXTENSIONS = TypeAdapter(ExtensionList)
TARGETS = TypeAdapter(TargetList)
LOADED = TypeAdapter(LoadedExtension)
ATTACHED = TypeAdapter(AttachedTarget)
CREATED = TypeAdapter(CreatedTarget)
EVALUATED = TypeAdapter(Evaluated)
NOTHING = TypeAdapter(dict[str, object])


async def http_json(url: str) -> object:
    """GET ``url`` and return the parsed JSON body."""
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return object_of(resp.json)


# meiva:note
# GET ``url`` and require a success status. For CDP's plain-text endpoints such as
# ``/json/close/<id>``, whose body is a sentence and not JSON.
async def http_ok(url: str) -> None:
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as client:
        (await client.get(url)).raise_for_status()


# meiva:note
# The browser-level websocket URL of the Chrome on `cdp_port`.
async def browser_ws_url(cdp_port: int) -> str:
    version = BROWSER_VERSION.validate_python(
        await http_json(f"http://127.0.0.1:{cdp_port}/json/version")
    )
    return version["webSocketDebuggerUrl"]


# meiva:note
# Send one CDP request on an open websocket and return its ``result`` as ``answer`` reads it.
#
# ``session_id`` addresses a flattened target session on the browser-level websocket. Messages that
# are not the reply to this request (CDP events, or a reply on another session's traffic) are
# skipped. Raises RuntimeError on a protocol-level error response.
async def cdp_call[Answer](
    ws: ClientConnection,
    ids: Iterator[int],
    method: str,
    params: Mapping[str, object],
    answer: TypeAdapter[Answer],
    *,
    session_id: str | None = None,
    observe: Callable[[dict[str, object]], None] | None = None,
) -> Answer:
    request_id = next(ids)
    request: dict[str, object] = {"id": request_id, "method": method, "params": params}
    if session_id is not None:
        request["sessionId"] = session_id
    await ws.send(json.dumps(request))
    while True:
        resp = object_of(json.loads, await asyncio.wait_for(ws.recv(), timeout=_WS_TIMEOUT_S))
        if not is_object_dict(resp):
            raise TypeError("a CDP message is not a JSON object")
        if resp.get("id") == request_id:
            break
        if observe is not None:
            observe(resp)
    if "error" in resp:
        raise RuntimeError(f"CDP {method} failed: {resp['error']}")
    return answer.validate_python(resp.get("result") or {})


# meiva:note
# Evaluate `expression` in an attached session and return its value (by value). Raises
# RuntimeError with the page's exception description when the evaluation threw.
async def cdp_evaluate(
    ws: ClientConnection,
    ids: Iterator[int],
    session_id: str,
    expression: str,
    *,
    await_promise: bool,
) -> object:
    params: dict[str, object] = {"expression": expression, "returnByValue": True}
    if await_promise:
        params["awaitPromise"] = True
    outcome = await cdp_call(ws, ids, "Runtime.evaluate", params, EVALUATED, session_id=session_id)
    if "exceptionDetails" in outcome:
        details = outcome["exceptionDetails"]
        thrown = details.get("exception", {}).get("description") or details.get("text")
        raise RuntimeError(thrown or "the evaluation threw")
    return outcome["result"].get("value")
