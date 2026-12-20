"""Attach one opted-in thread and expose its scoped live frames and history."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from base.host.boundary.json_values import is_object_list
from base.lm.harness.delivery import HarnessInput

from .admission import rejection_reason
from .frames import INVALID_REQUEST, JsonObject, JsonRpcError, TransportClosedError, as_object
from .requests import (
    INITIALIZED,
    initialize_request,
    steer_request,
    turn_start_request,
)
from .transport import AppServerTransport

type ThreadStatus = Literal["idle", "active"]
type TurnStatus = Literal["inProgress", "completed", "interrupted", "failed"]
type Frame = tuple[str, JsonObject]

_NOTIFICATIONS = {
    "thread/status/changed",
    "turn/started",
    "turn/completed",
    "item/started",
    "item/completed",
    "item/agentMessage/delta",
}


class DesktopTurn(BaseModel):
    model_config = ConfigDict(strict=True)
    id: Annotated[str, Field(min_length=1)]
    status: TurnStatus
    items: list[JsonObject]
    error: JsonObject | None = None
    duration_ms: int | None = Field(default=None, alias="durationMs")


class DesktopPage(BaseModel):
    model_config = ConfigDict(strict=True)
    data: list[DesktopTurn]
    next_cursor: str | None = Field(alias="nextCursor")
    backwards_cursor: str | None = Field(alias="backwardsCursor")


class DesktopAttachError(RuntimeError):
    """The selected thread could not be verified and subscribed on this daemon."""


class DesktopSteerRejectedError(RuntimeError):
    """The daemon confirmed that a steer was not submitted."""


def required_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Codex reply or event is missing a stable identifier")
    return value


def thread_status(raw: object) -> ThreadStatus:
    match as_object(raw).get("type"):
        case "idle":
            return "idle"
        case "active":
            return "active"
        case "notLoaded" | "systemError" as status:
            raise DesktopAttachError(f"Selected thread is {status} on this daemon")
        case _:
            raise ValueError("Unknown Codex thread status")


def input_key(item: JsonObject) -> str | None:
    if item.get("type") != "userMessage":
        return None
    client_id = item.get("clientId")
    echo = item.get("clientUserMessageId")
    if client_id is not None and echo is not None and client_id != echo:
        raise ValueError("Conflicting Codex input keys")
    key = client_id if client_id is not None else echo
    return None if key is None else required_id(key)


def input_text(item: JsonObject) -> str:
    content = item.get("content")
    if not is_object_list(content):
        raise ValueError("Codex userMessage is missing its content")
    return "\n".join(
        text
        for block in map(as_object, content)
        if block.get("type") == "text" and isinstance(text := block.get("text"), str)
    )


def _steer_rejected(error: JsonRpcError, expected: str) -> bool:
    return rejection_reason(error.code, error.message) is not None or (
        error.code == INVALID_REQUEST
        and error.message.startswith(f"expected active turn id `{expected}` but found `")
        and error.message.endswith("`")
    )


@dataclass(slots=True)
class DesktopSession:
    thread_id: str
    transport: AppServerTransport
    wake: asyncio.Event
    frames: list[Frame] = field(default_factory=list, init=False)
    failure: str | None = field(default=None, init=False)
    subscribed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        _ = required_id(self.thread_id)
        self.transport.on_notification(self._notification)
        self.transport.on_closed(self._closed)

    def _notification(self, method: str, params: JsonObject) -> None:
        if params.get("threadId") != self.thread_id or method not in _NOTIFICATIONS:
            return
        if len(self.frames) >= 8192:
            raise ValueError("Too many buffered Codex notifications")
        self.frames.append((method, params))
        self.wake.set()

    def _closed(self, reason: str) -> None:
        self.failure = reason
        self.wake.set()

    def _status(self, response: JsonObject) -> ThreadStatus:
        thread = as_object(response.get("thread"))
        if thread.get("id") != self.thread_id:
            raise DesktopAttachError("Daemon did not prove ownership of the selected thread")
        return thread_status(thread.get("status"))

    async def read_status(self) -> ThreadStatus:
        return self._status(
            await self.transport.request("thread/read", {"threadId": self.thread_id})
        )

    def _attach_request(self) -> tuple[str, JsonObject]:
        return "thread/resume", {"threadId": self.thread_id, "excludeTurns": True}

    async def attach(self) -> ThreadStatus:
        try:
            await self.transport.start()
            _ = await self.transport.request(*initialize_request())
            await self.transport.notify(INITIALIZED)
            _ = await self.read_status()
            self.subscribed = True
            return self._status(await self.transport.request(*self._attach_request()))
        except (OSError, JsonRpcError, TimeoutError, TransportClosedError) as error:
            raise DesktopAttachError(f"Cannot attach the selected Codex thread: {error}") from error

    async def close(self) -> None:
        try:
            if self.subscribed and self.failure is None:
                # Disconnect also releases the subscription if the daemon cannot answer.
                with suppress(OSError, JsonRpcError, TransportClosedError):
                    _ = await self.transport.request(
                        "thread/unsubscribe", {"threadId": self.thread_id}, timeout=2
                    )
        finally:
            await self.transport.close()

    def drain(self) -> list[Frame]:
        frames, self.frames = self.frames, []
        return frames

    async def history(
        self, *, direction: Literal["asc", "desc"], cursor: str | None, limit: int
    ) -> DesktopPage:
        return DesktopPage.model_validate(
            await self.transport.request(
                "thread/turns/list",
                {
                    "threadId": self.thread_id,
                    "sortDirection": direction,
                    "cursor": cursor,
                    "limit": limit,
                    "itemsView": "full",
                },
            )
        )

    async def send(self, item: HarnessInput, expected: str | None) -> str:
        if expected is None:
            reply = await self.transport.request(*turn_start_request(self.thread_id, item))
            return required_id(as_object(reply.get("turn")).get("id"))
        try:
            reply = await self.transport.request(*steer_request(self.thread_id, expected, item))
        except JsonRpcError as error:
            if _steer_rejected(error, expected):
                raise DesktopSteerRejectedError(str(error)) from error
            raise
        if reply.get("turnId") != expected:
            raise ValueError("Codex steer reply did not match the expected turn")
        return expected
