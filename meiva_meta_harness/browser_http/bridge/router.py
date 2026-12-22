"""Separate Bridge daemon HTTP and SSE transport."""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import suppress

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_ATTACHMENT_READ,
    BRIDGE_BINDINGS,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    MAX_BRIDGE_BODY_BYTES,
    BridgeAck,
    BridgeAttachmentRead,
    BridgeBinding,
    BridgeEvents,
    BridgeHint,
    BridgePull,
)
from meiva_meta_harness.browser_http.external_mcp import EventHub

from .protocol import BridgeRequestError, BridgeService, bridge_hint_key

_KEEPALIVE_SECONDS = 15


def _token(request: Request) -> str:
    if len(request.headers.getlist("authorization")) > 1:
        raise BridgeRequestError(400, "bad_request", "Duplicate Bridge credential header")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.casefold() != "bearer" or not token:
        raise BridgeRequestError(401, "unauthorized", "The local Meiva token is required")
    return token


def _error(error: BridgeRequestError) -> JSONResponse:
    detail: dict[str, object] = {"code": error.code, "message": str(error)}
    if error.watermark is not None:
        detail["watermark"] = error.watermark
    headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
    return JSONResponse(detail, status_code=error.status, headers=headers)


async def _json_body[T: BridgeBinding](request: Request, model: type[T]) -> T:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BRIDGE_BODY_BYTES:
            raise BridgeRequestError(400, "bad_request", "Bridge request exceeds size limit")
        data.extend(chunk)
    try:
        return model.model_validate_json(data, extra="forbid")
    except ValidationError as error:
        raise BridgeRequestError(400, "bad_request", "Invalid Bridge request schema") from error


def _query_binding(request: Request) -> BridgeBinding:
    params: dict[str, object] = dict(request.query_params)
    raw = params.get("generation")
    if (
        len(params) != len(request.query_params.multi_items())
        or not isinstance(raw, str)
        or len(raw) > 19
        or not raw.isascii()
        or not raw.isdecimal()
    ):
        raise BridgeRequestError(400, "bad_request", "Invalid Bridge hint parameters")
    params["generation"] = int(raw)
    try:
        return BridgeBinding.model_validate_json(json.dumps(params))
    except ValidationError as error:
        raise BridgeRequestError(400, "bad_request", "Invalid Bridge hint parameters") from error


def _frame(hint: BridgeHint) -> str:
    return f"data: {hint.model_dump_json()}\n\n"


def _hint_stream(
    request: Request,
    service: BridgeService,
    hub: EventHub,
    binding: BridgeBinding,
    token: str,
) -> StreamingResponse:
    key = bridge_hint_key(binding.agent_uuid)

    async def frames() -> AsyncGenerator[str]:
        queue = hub.subscribe_stream(key)
        try:
            # Subscribe before reading the first durable watermarks so a concurrent write
            # either appears in that snapshot or leaves a second hint in the queue.
            yield _frame(await service.hint(binding, token))
            while not await request.is_disconnected():
                # Periodic reconciliation has the same shape as a commit wakeup.
                with suppress(TimeoutError):
                    _ = await asyncio.wait_for(queue.get(), timeout=_KEEPALIVE_SECONDS)
                yield _frame(await service.hint(binding, token))
        except BridgeRequestError:
            return
        finally:
            hub.unsubscribe_stream(key, queue)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def create_bridge_router(service: BridgeService, hub: EventHub) -> APIRouter:
    router = APIRouter()

    @router.post(BRIDGE_PULL)
    async def pull(request: Request) -> Response:
        try:
            token = _token(request)
            body = await _json_body(request, BridgePull)
            result = await service.pull(body, token)
        except BridgeRequestError as error:
            return _error(error)
        return JSONResponse(result.model_dump(mode="json"))

    @router.post(BRIDGE_ACK)
    async def ack(request: Request) -> Response:
        try:
            token = _token(request)
            body = await _json_body(request, BridgeAck)
            result = await service.ack(body, token)
        except BridgeRequestError as error:
            return _error(error)
        return JSONResponse(result.model_dump(mode="json"))

    @router.post(BRIDGE_EVENTS)
    async def events(request: Request) -> Response:
        try:
            token = _token(request)
            body = await _json_body(request, BridgeEvents)
            result = await service.events(body, token)
        except BridgeRequestError as error:
            return _error(error)
        return JSONResponse(result.model_dump(mode="json"))

    @router.post(BRIDGE_ATTACHMENT_READ)
    async def read_attachment(request: Request) -> Response:
        try:
            token = _token(request)
            body = await _json_body(request, BridgeAttachmentRead)
            result = await service.read_attachment(body, token)
        except BridgeRequestError as error:
            return _error(error)
        return JSONResponse(result.model_dump(mode="json"))

    @router.get(BRIDGE_BINDINGS)
    async def bindings(request: Request) -> Response:
        try:
            result = await service.read_bindings(_token(request))
        except BridgeRequestError as error:
            return _error(error)
        return JSONResponse(result.model_dump(mode="json"))

    @router.get(BRIDGE_HINTS)
    async def hints(request: Request) -> Response:
        try:
            token = _token(request)
            binding = _query_binding(request)
            _ = await service.hint(binding, token)
        except BridgeRequestError as error:
            return _error(error)
        return _hint_stream(request, service, hub, binding, token)

    return router
