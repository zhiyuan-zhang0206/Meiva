# meiva:note
# A finite local HTTP provider, not a chat-model implementation. The real decision and LangChain
# adapters serialize requests and parse replies. The listener persists the bytes it received;
# tests inspect that receipt rather than replacing or spying on model calls.
from __future__ import annotations

import json
import re
import socket
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import TracebackType
from typing import Self, TypedDict

import httpx
from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of


class _Receipt(TypedDict):
    path: str
    body: dict[str, object]


_RECEIPT = TypeAdapter(_Receipt)


# meiva:note
# A decoded JSON object of a recorded request; anything else is a wrong receipt.
def as_object(value: object) -> dict[str, object]:
    if not is_object_dict(value):
        raise TypeError("expected a JSON object")
    return value


# meiva:note
# The client socket of an HTTP handler, which `StreamRequestHandler` types as `Any`.
def _socket_of(value: object) -> socket.socket:
    if not isinstance(value, socket.socket):
        raise TypeError("an HTTP handler's connection is a socket")
    return value


DEFAULT_REPLY = '{"suggestions": ["Yes, go ahead.", "Wait, explain the plan first."]}'


@dataclass(frozen=True)
class GateReply:
    probability: float = 0.9
    status: int = 200
    body: str | None = None


@dataclass(frozen=True)
class DraftReply:
    text: str = DEFAULT_REPLY
    status: str = "completed"
    http_status: int = 200
    wait_for_disconnect: bool = False
    error_message: str | None = None


# meiva:note
# The provider contract already accepts an HTTP transport. This adapter changes only the network
# destination, then delegates socket I/O to httpx's real transport; it never answers a request.
class LocalTransport(httpx.AsyncBaseTransport):
    def __init__(self, base_url: str) -> None:
        self._url = httpx.URL(base_url)
        self._network = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(
            scheme=self._url.scheme, host=self._url.host, port=self._url.port
        )
        return await self._network.handle_async_request(request)

    async def __aenter__(self) -> Self:
        await self._network.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await self._network.__aexit__(exc_type, exc_value, traceback)


class ProviderWire:
    def __init__(self, directory: Path, gate: tuple[GateReply, ...], draft: DraftReply) -> None:
        if not gate:
            raise ValueError("a gate script needs at least one reply")
        self.directory = directory
        directory.mkdir()
        self.started, self.disconnected = Event(), Event()
        self._gate = gate
        self._draft = draft
        self._ordinal = 0
        wire = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 2

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                parsed = as_object(object_of(json.loads, body))
                ordinal = wire._ordinal
                wire._ordinal += 1
                (directory / f"{ordinal}.json").write_text(
                    json.dumps({"path": self.path, "body": parsed})
                )
                if self.path in ("/v1/systemone", "/decisions/v1/systemone", "/v1beta/decisions"):
                    gemini = self.path == "/v1beta/decisions"
                    liquid = self.path == "/decisions/v1/systemone"
                    questions = as_object(parsed["questions"])
                    if gemini and any(
                        not re.fullmatch(r"^[A-Za-z0-9_-]{1,64}$", qid) for qid in questions
                    ):
                        self.answer(
                            400,
                            json.dumps(
                                {
                                    "error": {
                                        "code": 400,
                                        "message": "question IDs must be 1-64 characters matching [A-Za-z0-9_-]+",
                                        "status": "INVALID_ARGUMENT",
                                    }
                                }
                            ),
                        )
                        return
                    replies = wire.gate_receipts()
                    reply = gate[min(len(replies) - 1, len(gate) - 1)]
                    response_model = (
                        "gemini-decision-1"
                        if gemini
                        else ("d1.2-ultra" if liquid else "jev-1.13.0")
                    )
                    data = (
                        reply.body
                        if reply.body is not None
                        else json.dumps(
                            {
                                "model": response_model,
                                "answers": {
                                    qid: {
                                        "type": "noul",
                                        "noul": reply.probability,
                                        "confidence": max(reply.probability, 1 - reply.probability),
                                    }
                                    for qid in questions
                                },
                                "usage": (
                                    {"total_input_tokens": 80, "total_output_tokens": 0}
                                    if gemini
                                    else {"input_tokens": 80, "output_tokens": 0}
                                ),
                            }
                        )
                    )
                    self.answer(reply.status, data)
                elif self.path == "/responses":
                    wire.started.set()
                    if draft.wait_for_disconnect:
                        connection = _socket_of(getattr(self, "connection", None))
                        connection.settimeout(2)
                        with suppress(TimeoutError):
                            try:
                                if connection.recv(1) == b"":
                                    wire.disconnected.set()
                            except ConnectionResetError:
                                wire.disconnected.set()
                        return
                    self.answer(draft.http_status, json.dumps(wire.response()))
                else:
                    self.answer(404, "{}")

            def answer(self, status: int, body: str) -> None:
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = False
        self._thread = Thread(
            target=partial(self._server.serve_forever, poll_interval=0.01), daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)
        assert not self._thread.is_alive()

    def gate_receipts(self) -> list[dict[str, object]]:
        return self._receipts("/v1/systemone", "/decisions/v1/systemone", "/v1beta/decisions")

    def draft_receipts(self) -> list[dict[str, object]]:
        return self._receipts("/responses")

    def _receipts(self, *paths: str) -> list[dict[str, object]]:
        records = [
            _RECEIPT.validate_json(p.read_text()) for p in sorted(self.directory.glob("*.json"))
        ]
        return [record["body"] for record in records if record["path"] in paths]

    def response(self) -> dict[str, object]:
        return {
            "id": "resp_test",
            "object": "response",
            "created_at": 1,
            "status": self._draft.status,
            "error": (
                {"code": "server_error", "message": self._draft.error_message}
                if self._draft.error_message is not None
                else None
            ),
            "model": "deepseek-flash",
            "output": [
                {
                    "type": "message",
                    "id": "msg_test",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": self._draft.text, "annotations": []}
                    ],
                }
            ],
            "usage": {
                "input_tokens": 120,
                "output_tokens": 14,
                "total_tokens": 134,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        }
