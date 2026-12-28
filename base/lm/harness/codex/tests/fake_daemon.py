"""Codex's WebSocket JSON-RPC over a disposable Unix socket."""

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from websockets.asyncio.server import ServerConnection, serve

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.codex.frames import JsonObject, as_object

THREAD = "0190a000-0000-7000-8000-0000000000dd"


@dataclass
class FakeDaemon:
    turns: list[JsonObject] = field(default_factory=list)
    calls: list[tuple[str, JsonObject]] = field(default_factory=list)
    subscribers: set[ServerConnection] = field(default_factory=set)
    active: str | None = None
    loaded: bool = True
    source: str = "vscode"
    effort: str | None = None
    auto_finish: bool = True
    drop_reply: bool = False
    omit_key: bool = False
    steer_race: Literal["none", "ended", "replaced"] = "none"
    # Refuse steers while the turn stays reported as active.
    refuse_steer: bool = False
    requested_keys: list[str] = field(default_factory=list)

    async def serve(self, ws: ServerConnection) -> None:
        stage = 0
        try:
            async for wire in ws:
                frame = as_object(object_of(json.loads, wire))
                method = str(frame["method"])
                params = as_object(frame.get("params"))
                self.calls.append((method, params))
                if method == "initialize":
                    assert stage == 0
                    stage = 1
                    result: JsonObject | None = {"userAgent": "codex/0.179.0"}
                elif method == "initialized":
                    assert stage == 1 and "id" not in frame
                    stage = 2
                    continue
                else:
                    assert stage == 2
                    assert params.get("threadId") == THREAD
                    result = await self.rpc(ws, method, params, frame["id"])
                if result is not None:
                    await ws.send(json.dumps({"id": frame["id"], "result": result}))
        finally:
            self.subscribers.discard(ws)

    def thread(self) -> JsonObject:
        status = "notLoaded" if not self.loaded else ("active" if self.active else "idle")
        return {"id": THREAD, "source": self.source, "status": {"type": status}, "turns": []}

    async def rpc(
        self, ws: ServerConnection, method: str, params: JsonObject, request_id: object
    ) -> JsonObject | None:
        if method == "thread/read":
            assert params == {"threadId": THREAD}
            return {"thread": self.thread()}
        if method == "thread/resume":
            assert params == {"threadId": THREAD, "excludeTurns": True}
            self.loaded = True
            self.subscribers.add(ws)
            return {
                "thread": self.thread(),
                "approvalPolicy": "on-request",
                "reasoningEffort": self.effort,
            }
        if method == "thread/turns/list":
            return self.history(params)
        if method == "thread/unsubscribe":
            self.subscribers.remove(ws)
            return {"status": "unsubscribed"}
        assert method in {"turn/start", "turn/steer"}
        assert ws in self.subscribers
        return await self.submit(ws, method, params, request_id)

    def history(self, params: JsonObject) -> JsonObject:
        assert params["itemsView"] == "full"
        direction = params["sortDirection"]
        limit = params["limit"]
        cursor = params["cursor"]
        assert isinstance(limit, int)
        if direction == "desc":
            end = int(str(cursor).split(":")[1]) if cursor is not None else len(self.turns)
            first = max(0, end - limit)
            newest = len(self.turns) - 1
            return {
                "data": self.turns[first:end][::-1],
                "nextCursor": f"older:{first}" if first > 0 else None,
                "backwardsCursor": f"previous:{newest}" if newest >= 0 else None,
            }
        assert direction == "asc"
        start = int(str(cursor).split(":")[1]) if cursor is not None else 0
        stop = start + limit
        return {
            "data": self.turns[start:stop],
            "nextCursor": f"next:{stop}" if stop < len(self.turns) else None,
            "backwardsCursor": f"previous:{start}" if start < len(self.turns) else None,
        }

    async def _can_steer(
        self, ws: ServerConnection, params: JsonObject, request_id: object
    ) -> bool:
        assert set(params) == {"threadId", "input", "clientUserMessageId", "expectedTurnId"}
        expected = params["expectedTurnId"]
        if self.steer_race != "none":
            await self.finish("Desktop finished before steer")
            if self.steer_race == "replaced":
                _ = await self.start("Desktop replacement turn")
        if expected == self.active and not self.refuse_steer:
            return True
        message = (
            f"expected active turn id `{expected}` but found `{self.active}`"
            if self.active and not self.refuse_steer
            else "no active turn to steer"
        )
        await ws.send(json.dumps({"id": request_id, "error": {"code": -32600, "message": message}}))
        return False

    async def submit(
        self, ws: ServerConnection, method: str, params: JsonObject, request_id: object
    ) -> JsonObject | None:
        key, blocks = params["clientUserMessageId"], params["input"]
        assert isinstance(key, str) and is_object_list(blocks)
        (block,) = blocks
        content = as_object(block).get("text")
        assert isinstance(content, str)
        if method == "turn/steer":
            if not await self._can_steer(ws, params, request_id):
                return None
        else:
            assert set(params) == {"threadId", "input", "clientUserMessageId"}
        self.requested_keys.append(key)
        if self.active is None:
            _ = await self.start()
        turn = self.active
        await self.user_item(content, key=None if self.omit_key else key)
        if self.auto_finish:
            await self.finish(f"Echo {content}")
        if self.drop_reply:
            await ws.close()
            return None
        if method == "turn/start":
            return {"turn": {"id": turn, "status": "inProgress", "items": []}}
        return {"turnId": turn}

    async def notify(self, method: str, params: JsonObject, *, thread: str = THREAD) -> None:
        frame = json.dumps({"method": method, "params": {"threadId": thread, **params}})
        for ws in tuple(self.subscribers):
            await ws.send(frame)

    def items(self) -> list[object]:
        items = self.turns[-1]["items"]
        assert is_object_list(items)
        return items

    async def start(self, content: str | None = None) -> str:
        assert self.active is None
        self.active = f"turn-{len(self.turns) + 1}"
        turn: JsonObject = {"id": self.active, "status": "inProgress", "items": []}
        self.turns.append(turn)
        await self.notify("turn/started", {"turn": turn})
        if content is not None:
            await self.user_item(content)
        return self.active

    async def user_item(self, content: str, *, key: str | None = None) -> None:
        item: JsonObject = {
            "id": f"item-{len(self.items()) + 1}",
            "type": "userMessage",
            "clientId": key,
            "content": [{"type": "text", "text": content}],
        }
        self.items().append(item)
        await self.notify("item/completed", {"turnId": self.active, "item": item})

    async def finish(self, text: str) -> None:
        assert self.active is not None
        item_id = f"item-{len(self.items()) + 1}"
        item: JsonObject = {
            "id": item_id,
            "type": "agentMessage",
            "text": text,
            "phase": "final_answer",
        }
        for delta in (text[:4], text[4:]):
            await self.notify(
                "item/agentMessage/delta",
                {"turnId": self.active, "itemId": item_id, "delta": delta},
            )
        self.items().append(item)
        await self.notify("item/completed", {"turnId": self.active, "item": item})
        finished = self.turns[-1]
        finished.update(status="completed", durationMs=20)
        await self.notify("turn/completed", {"turn": {**finished, "items": []}})
        self.active = None


@asynccontextmanager
async def daemon_socket(daemon: FakeDaemon) -> AsyncGenerator[Path]:
    with TemporaryDirectory(prefix="codex-fake-") as directory:
        path = Path(directory) / "app.sock"
        async with serve(daemon.serve, unix=True, path=str(path)):
            yield path
