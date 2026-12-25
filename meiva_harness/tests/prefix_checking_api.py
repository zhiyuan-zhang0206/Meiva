"""A local Messages API that signs its thinking and runs Anthropic's prefix check on it.

Every thinking block records the exact JSON sent before it. A later request whose bytes before that
block differ is refused as claude 5.6 refuses it, or answered without the block under `drop_block`.
https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks
"""

from __future__ import annotations

import json
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_REFUSAL = (
    "{path}: Invalid `signature` in `thinking` block. The block is bound to a different "
    "conversation. Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` "
    'to "drop_block".'
)


@dataclass(frozen=True)
class RunCode:
    """A scripted reply that calls `execute_code`."""

    code: str


@dataclass(frozen=True)
class Say:
    """A scripted reply that ends the turn, reporting `input_tokens` of context."""

    text: str
    input_tokens: int = 1


def _messages(body: dict[str, object]) -> list[dict[str, object]]:
    messages = body["messages"]
    assert is_object_list(messages)
    return [message for message in messages if is_object_dict(message)]


def _prefix(body: dict[str, object], messages: list[dict[str, object]]) -> str:
    return json.dumps([body.get("system"), body.get("tools"), messages])


@dataclass
class PrefixCheckingApi:
    script: list[RunCode | Say]
    url: str = ""
    requests: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    refused: list[str] = field(default_factory=list[str])
    checked: int = 0
    _bound: dict[str, str] = field(default_factory=dict[str, str])

    def _invalid_blocks(self, body: dict[str, object]) -> list[str]:
        messages = _messages(body)
        paths: list[str] = []
        for index, message in enumerate(messages):
            content = message["content"]
            if message["role"] != "assistant" or not is_object_list(content):
                continue
            for position, block in enumerate(content):
                if not is_object_dict(block) or block.get("type") != "thinking":
                    continue
                self.checked += 1
                before = _prefix(body, messages[:index]) + json.dumps(content[:position])
                if self._bound[str(block["signature"])] != before:
                    paths.append(f"messages.{index}.content.{position}")
        return paths

    def change_the_past(self) -> None:
        """Every block so far was produced after other content than the harness sends now, as after
        a release that rewords the tool."""
        self._bound = dict.fromkeys(self._bound, "other content")

    def answer(self, body: dict[str, object]) -> tuple[int, str, str]:
        """Status, content type and payload for one request."""
        self.requests.append(body)
        invalid = self._invalid_blocks(body)
        thinking = body.get("thinking")
        binding = thinking.get("block_binding") if is_object_dict(thinking) else None
        if invalid and binding != {"prefix_mismatch_behavior": "drop_block"}:
            self.refused.append(invalid[0])
            error = {
                "type": "invalid_request_error",
                "message": _REFUSAL.format(path=invalid[0]),
            }
            return 400, "application/json", json.dumps({"type": "error", "error": error})
        if not self.script:
            error = {"type": "invalid_request_error", "message": "the script has no reply left"}
            return 400, "application/json", json.dumps({"type": "error", "error": error})
        before = _prefix(body, _messages(body)) + json.dumps([])
        signature = sha256(f"{len(self.requests)}{before}".encode()).hexdigest()
        self._bound[signature] = before
        dropped = [
            {"type": "thinking_dropped", "path": path, "reason": "prefix_binding_mismatch"}
            for path in invalid
        ]
        step = self.script.pop(0)
        if not body.get("stream"):
            assert isinstance(step, Say)
            return 200, "application/json", json.dumps(_whole_reply(step, body["model"], signature))
        events = _reply_events(step, body["model"], signature, dropped)
        return (
            200,
            "text/event-stream",
            "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events),
        )


def _block_events(
    index: int, block: dict[str, object], deltas: list[dict[str, object]]
) -> list[dict[str, object]]:
    return [
        {"type": "content_block_start", "index": index, "content_block": block},
        *({"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas),
        {"type": "content_block_stop", "index": index},
    ]


def _whole_reply(step: Say, model: object, signature: str) -> dict[str, object]:
    """The answer to a request that did not ask for a stream."""
    return {
        "id": f"msg_{signature[:16]}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": step.text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": step.input_tokens, "output_tokens": 1},
    }


def _reply_events(
    step: RunCode | Say, model: object, signature: str, dropped: list[dict[str, str]]
) -> list[dict[str, object]]:
    if isinstance(step, RunCode):
        stop, tokens = "tool_use", 1
        reply = _block_events(
            1,
            {
                "type": "tool_use",
                "id": f"toolu_{signature[:16]}",
                "name": "execute_code",
                "input": {},
            },
            [{"type": "input_json_delta", "partial_json": json.dumps({"code": step.code})}],
        )
    else:
        stop, tokens = "end_turn", step.input_tokens
        reply = _block_events(
            1, {"type": "text", "text": ""}, [{"type": "text_delta", "text": step.text}]
        )
    message: dict[str, object] = {
        "id": f"msg_{signature[:16]}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": tokens, "output_tokens": 1},
        "input_transformations": dropped,
    }
    return [
        {"type": "message_start", "message": message},
        *_block_events(
            0,
            {"type": "thinking", "thinking": "", "signature": ""},
            [
                {"type": "thinking_delta", "thinking": "considering"},
                {"type": "signature_delta", "signature": signature},
            ],
        ),
        *reply,
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop, "stop_sequence": None},
            "usage": {"input_tokens": tokens, "output_tokens": 1},
        },
        {"type": "message_stop"},
    ]


@contextmanager
def prefix_checking_api(script: list[RunCode | Say]) -> Generator[PrefixCheckingApi]:
    api = PrefixCheckingApi(script)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            body = object_of(json.loads, self.rfile.read(int(self.headers["Content-Length"])))
            assert is_object_dict(body)
            status, kind, payload = api.answer(body)
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload.encode())))
            self.end_headers()
            _ = self.wfile.write(payload.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    api.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield api
    finally:
        server.shutdown()
        server.server_close()
