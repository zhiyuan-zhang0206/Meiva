"""Attach one opted-in thread and expose its scoped live frames and history."""

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from base.api_contracts.harness.model.reasoning_effort import EFFORT_VOCAB
from base.host.boundary.json_values import is_object_list
from base.lm.harness.delivery import HarnessInput

from .app_server.admission import rejection_reason
from .app_server.requests import (
    INITIALIZED,
    initialize_request,
    steer_request,
    turn_start_request,
)
from .app_server.transport import AppServerTransport
from .frames import (
    INVALID_REQUEST,
    JsonObject,
    JsonRpcError,
    TransportClosedError,
    as_object,
    as_text,
)

# `notLoaded` is a closed thread: its history is readable, and `thread/resume` loads it.
type ThreadStatus = Literal["idle", "active", "notLoaded"]
type TurnStatus = Literal["inProgress", "completed", "interrupted", "failed"]
type Frame = tuple[str, JsonObject]

_NOTIFICATIONS = {
    "thread/status/changed",
    "thread/settings/updated",
    "model/rerouted",
    "thread/tokenUsage/updated",
    "turn/started",
    "turn/completed",
    "item/started",
    "item/completed",
    "item/agentMessage/delta",
    "item/reasoning/summaryTextDelta",
    "item/reasoning/textDelta",
}
_CHILD_NOTIFICATIONS = frozenset(
    {"thread/status/changed", "turn/started", "turn/completed", "error"}
)
# A child's items that start or end work of its own.
_CHILD_ITEMS = frozenset({"commandExecution", "subAgentActivity"})
_MAX_CHILD_FRAMES = 2048


def _is_child_frame(method: str, params: JsonObject) -> bool:
    if method in _CHILD_NOTIFICATIONS:
        return True
    if method not in ("item/started", "item/completed"):
        return False
    return as_object(params.get("item")).get("type") in _CHILD_ITEMS


def validated_reasoning_effort(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TypeError(f"Invalid Codex reasoning effort: {raw!r}")
    effort = raw.strip()
    if not effort:
        return None
    if effort not in EFFORT_VOCAB:
        raise ValueError(f"Unknown Codex reasoning effort: {effort!r}")
    return effort


class DesktopTurn(BaseModel):
    model_config = ConfigDict(strict=True)
    id: Annotated[str, Field(min_length=1)]
    status: TurnStatus
    items: list[JsonObject]
    error: JsonObject | None = None
    duration_ms: int | None = Field(default=None, alias="durationMs")
    started_at: int | None = Field(default=None, alias="startedAt")
    completed_at: int | None = Field(default=None, alias="completedAt")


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
        case "notLoaded":
            return "notLoaded"
        case "systemError":
            raise DesktopAttachError("Selected thread is in systemError on this daemon")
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


def input_images(item: JsonObject) -> tuple[tuple[Literal["url", "local_path"], str], ...]:
    content = item.get("content")
    if not is_object_list(content):
        return ()
    images: list[tuple[Literal["url", "local_path"], str]] = []
    for block in map(as_object, content):
        kind = block.get("type")
        if kind == "image":
            uri = as_text(block.get("url")) or as_text(block.get("image_url"))
            if uri:
                images.append(("url", uri))
        elif kind == "localImage":
            path = as_text(block.get("path"))
            if path:
                images.append(("local_path", path))
    return tuple(images)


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
    child_frames: deque[Frame] = field(
        default_factory=lambda: deque(maxlen=_MAX_CHILD_FRAMES), init=False
    )
    failure: str | None = field(default=None, init=False)
    subscribed: bool = field(default=False, init=False)
    model: str | None = field(default=None, init=False)
    reasoning_effort: str | None = field(default=None, init=False)
    rollout_path: str | None = field(default=None, init=False)
    source: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        _ = required_id(self.thread_id)
        self.transport.on_notification(self._notification)
        self.transport.on_closed(self._closed)

    def _notification(self, method: str, params: JsonObject) -> None:
        target = params.get("threadId")
        if target != self.thread_id:
            if isinstance(target, str) and target and _is_child_frame(method, params):
                self.child_frames.append((method, params))
                self.wake.set()
            return
        if method not in _NOTIFICATIONS:
            return
        if len(self.frames) >= 8192:
            raise ValueError("Too many buffered Codex notifications")
        self.frames.append((method, params))
        self.wake.set()

    def _closed(self, reason: str) -> None:
        self.failure = reason
        self.wake.set()

    def _capture_metadata(self, response: JsonObject, thread: JsonObject) -> None:
        raw_model = as_text(response.get("model")) or as_text(thread.get("model"))
        if raw_model and raw_model.strip():
            self.model = raw_model.strip()
        if "reasoningEffort" in response:
            self.reasoning_effort = validated_reasoning_effort(response.get("reasoningEffort"))
        elif "reasoningEffort" in thread:
            self.reasoning_effort = validated_reasoning_effort(thread.get("reasoningEffort"))
        self.source = as_text(thread.get("source"))
        raw_path = as_text(thread.get("path"))
        if raw_path and raw_path.strip():
            self.rollout_path = raw_path.strip()

    def _status(self, response: JsonObject) -> ThreadStatus:
        thread = as_object(response.get("thread"))
        if thread.get("id") != self.thread_id:
            raise DesktopAttachError("Daemon did not prove ownership of the selected thread")
        self._capture_metadata(response, thread)
        return thread_status(thread.get("status"))

    async def read_status(self) -> ThreadStatus:
        return self._status(
            await self.transport.request("thread/read", {"threadId": self.thread_id})
        )

    async def subscribe(self) -> ThreadStatus:
        """Follow the thread's events; the daemon loads a closed thread to do so."""
        self.subscribed = True
        return self._status(
            await self.transport.request(
                "thread/resume", {"threadId": self.thread_id, "excludeTurns": True}
            )
        )

    async def attach(self) -> ThreadStatus:
        """Connect and follow an open thread. A closed one is left closed."""
        try:
            await self.transport.start()
            _ = await self.transport.request(*initialize_request())
            await self.transport.notify(INITIALIZED)
            status = await self.read_status()
            return status if status == "notLoaded" else await self.subscribe()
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

    def drain_child_frames(self) -> list[Frame]:
        frames = list(self.child_frames)
        self.child_frames.clear()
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
