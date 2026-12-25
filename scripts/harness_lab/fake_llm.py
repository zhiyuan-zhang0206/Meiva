"""Programmable stdlib-only local Fake LLM HTTP/SSE server.

Supports Anthropic Messages (`POST /v1/messages`), OpenAI Responses (`POST /v1/responses`),
and OpenAI Chat Completions (`POST /v1/chat/completions`) with zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import socket
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TypeGuard
from urllib.parse import urlsplit

if __package__ in (None, ""):
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from scripts.harness_lab.scenarios import (
    SCENARIOS,
    ContentBlock,
    ErrorSpec,
    Scenario,
    TurnStep,
    get_scenario,
)

_REDACTED_HEADERS = frozenset({"authorization", "x-api-key", "api-key", "proxy-authorization"})


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    """One HTTP request observed by `FakeLLMServer` (auth headers redacted)."""

    method: str
    path: str
    headers: dict[str, str]
    body: dict[str, object] | None


def _split_chunks(text: str, chunk_size: int) -> list[str]:
    if chunk_size <= 0 or len(text) <= chunk_size:
        return [text]
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


def _anthropic_block_json(block: ContentBlock) -> dict[str, object]:
    if block.kind == "thinking":
        return {"type": "thinking", "thinking": block.text, "signature": block.signature}
    if block.kind == "tool_use":
        return {
            "type": "tool_use",
            "id": block.tool_id or "toolu_synth_01",
            "name": block.tool_name or "Bash",
            "input": block.tool_input or {},
        }
    return {"type": "text", "text": block.text}


def _anthropic_message_json(message_id: str, model: str, step: TurnStep) -> dict[str, object]:
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [_anthropic_block_json(block) for block in step.blocks],
        "stop_reason": step.stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": step.input_tokens,
            "output_tokens": step.output_tokens,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        },
    }


def _anthropic_error_json(error: ErrorSpec) -> dict[str, object]:
    return {
        "type": "error",
        "error": {
            "type": error.error_type,
            "message": error.message,
        },
    }


def _openai_error_json(error: ErrorSpec) -> dict[str, object]:
    return {
        "error": {
            "type": error.error_type,
            "message": error.message,
            "code": error.error_type,
        }
    }


def _combined_text(step: TurnStep) -> str:
    return "\n".join(block.text for block in step.blocks if block.kind == "text")


def _combined_thinking(step: TurnStep) -> str:
    return "\n".join(block.text for block in step.blocks if block.kind == "thinking")


def _responses_tool_call(
    block: ContentBlock, *, prefer_exec_command: bool
) -> tuple[str, dict[str, object]]:
    name = block.tool_name or "Bash"
    args = dict(block.tool_input or {})
    if prefer_exec_command and name == "Bash" and "command" in args:
        return "exec_command", {"cmd": args["command"]}
    return name, args


def _openai_responses_json(
    response_id: str,
    model: str,
    step: TurnStep,
    *,
    prefer_exec_command: bool = False,
) -> dict[str, object]:
    output: list[dict[str, object]] = []
    for index, block in enumerate(step.blocks, start=1):
        if block.kind == "thinking":
            output.append(
                {
                    "id": f"rs_lab_{index:02d}",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": block.text}],
                }
            )
        elif block.kind == "tool_use":
            tool_name, tool_args = _responses_tool_call(
                block, prefer_exec_command=prefer_exec_command
            )
            output.append(
                {
                    "id": f"fc_lab_{index:02d}",
                    "type": "function_call",
                    "call_id": block.tool_id or f"call_lab_{index:02d}",
                    "name": tool_name,
                    "arguments": json.dumps(tool_args),
                    "status": "completed",
                }
            )
        else:
            output.append(
                {
                    "id": f"msg_lab_{index:02d}",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": block.text,
                            "annotations": [],
                        }
                    ],
                }
            )
    return {
        "id": response_id,
        "object": "response",
        "created_at": 1767225600,
        "status": "completed",
        "model": model,
        "output": output,
        "usage": {
            "input_tokens": step.input_tokens,
            "output_tokens": step.output_tokens,
            "total_tokens": step.input_tokens + step.output_tokens,
        },
    }


def _openai_chat_json(completion_id: str, model: str, step: TurnStep) -> dict[str, object]:
    message: dict[str, object] = {
        "role": "assistant",
        "content": _combined_text(step) or None,
    }
    tool_calls = [
        {
            "id": block.tool_id or f"call_lab_{idx:02d}",
            "type": "function",
            "function": {
                "name": block.tool_name or "Bash",
                "arguments": json.dumps(block.tool_input or {}),
            },
        }
        for idx, block in enumerate(step.blocks, start=1)
        if block.kind == "tool_use"
    ]
    if tool_calls:
        message["tool_calls"] = tool_calls
    finish_reason = "tool_calls" if tool_calls else "stop"
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": 1767225600,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": step.input_tokens,
            "completion_tokens": step.output_tokens,
            "total_tokens": step.input_tokens + step.output_tokens,
        },
    }


def _openai_chat_tool_calls(step: TurnStep) -> list[dict[str, object]]:
    return [
        {
            "index": idx,
            "id": block.tool_id or f"call_lab_{idx:02d}",
            "type": "function",
            "function": {
                "name": block.tool_name or "Bash",
                "arguments": json.dumps(block.tool_input or {}),
            },
        }
        for idx, block in enumerate(b for b in step.blocks if b.kind == "tool_use")
    ]


def _format_sse(event: str | None, payload: dict[str, object] | str) -> bytes:
    lines: list[str] = []
    if event is not None:
        lines.append(f"event: {event}")
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    lines.append(f"data: {data}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


class _CliArgs(argparse.Namespace):
    scenario: str
    port: int

    def __init__(self) -> None:
        super().__init__()
        self.scenario = "multi_block_thinking"
        self.port = 0


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_raw_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _read_chunked_body(rfile: io.BufferedIOBase) -> bytes:
    chunks: list[bytes] = []
    while True:
        size_line = rfile.readline()
        if not size_line:
            break
        token = size_line.strip().split(b";", 1)[0]
        if not token:
            continue
        size = int(token, 16)
        if size == 0:
            _ = rfile.readline()
            break
        chunks.append(rfile.read(size))
        _ = rfile.readline()
    return b"".join(chunks)


def _error_headers(error: ErrorSpec) -> dict[str, str]:
    headers = dict(error.extra_headers)
    if error.retry_after is not None:
        headers["Retry-After"] = error.retry_after
    return headers


def _redact_headers(headers: Mapping[str, str] | list[tuple[str, str]]) -> dict[str, str]:
    pairs = headers.items() if isinstance(headers, Mapping) else headers
    redacted: dict[str, str] = {}
    for key, value in pairs:
        lower = key.lower()
        redacted[lower] = "<REDACTED>" if lower in _REDACTED_HEADERS else value
    return redacted


class _ServerState:
    def __init__(self, scenario: Scenario) -> None:
        self._lock = threading.Lock()
        self.scenario = scenario
        self.requests: list[RecordedRequest] = []
        self._step_cursor = 0
        self._dropped_sse = 0
        self._message_seq = 0
        self.release_event = threading.Event()
        self.stream_started = threading.Event()

    def set_scenario(self, scenario: Scenario) -> None:
        with self._lock:
            self.scenario = scenario
            self._step_cursor = 0
            self._dropped_sse = 0
            self._message_seq = 0
            self.release_event.clear()
            self.stream_started.clear()

    def record(self, req: RecordedRequest) -> None:
        with self._lock:
            self.requests.append(req)

    def snapshot_requests(self) -> list[RecordedRequest]:
        with self._lock:
            return list(self.requests)

    def should_drop_sse(self) -> bool:
        with self._lock:
            if self._dropped_sse < self.scenario.drop_sse_attempts:
                self._dropped_sse += 1
                return True
            return False

    def next_step(self) -> tuple[str, str, TurnStep, int]:
        with self._lock:
            scenario = self.scenario
            if not scenario.steps:
                raise RuntimeError(f"Scenario {scenario.name!r} defines no steps")
            idx = min(self._step_cursor, len(scenario.steps) - 1)
            self._step_cursor += 1
            self._message_seq += 1
            return (
                f"msg_lab_{self._message_seq:02d}",
                scenario.model,
                scenario.steps[idx],
                scenario.sse_chunk_size,
            )

    def current_error(self) -> ErrorSpec | None:
        with self._lock:
            return self.scenario.error


class FakeLLMServer:
    """Thread-backed local HTTP/SSE Fake LLM server bound to 127.0.0.1."""

    def __init__(
        self,
        scenario: Scenario | str = "multi_block_thinking",
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        resolved = get_scenario(scenario) if isinstance(scenario, str) else scenario
        self._state = _ServerState(resolved)
        self._httpd = _make_httpd(host, port, self._state)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._started = False

    @property
    def host(self) -> str:
        return str(self._httpd.server_address[0])

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def requests(self) -> list[RecordedRequest]:
        return self._state.snapshot_requests()

    @property
    def stream_started(self) -> threading.Event:
        return self._state.stream_started

    def release(self) -> None:
        """Unblock any paused SSE stream."""
        self._state.release_event.set()

    def set_scenario(self, scenario: Scenario | str) -> None:
        resolved = get_scenario(scenario) if isinstance(scenario, str) else scenario
        self._state.set_scenario(resolved)

    def start(self) -> FakeLLMServer:
        if not self._started:
            self._thread.start()
            self._started = True
        return self

    def close(self) -> None:
        self._state.release_event.set()
        if self._started:
            self._httpd.shutdown()
            self._thread.join(timeout=5.0)
            self._started = False
        self._httpd.server_close()

    def __enter__(self) -> FakeLLMServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _make_httpd(host: str, port: int, state: _ServerState) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def _send_json(
            self,
            status_code: int,
            payload: dict[str, object],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

        def _start_sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

        def _write_sse(self, event: str | None, payload: dict[str, object] | str) -> bool:
            try:
                self.wfile.write(_format_sse(event, payload))
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        def _drop_socket(self) -> None:
            self.close_connection = True
            attrs = _object_of(vars, self)
            conn = attrs.get("connection") if _is_raw_dict(attrs) else None
            if isinstance(conn, socket.socket):
                with contextlib.suppress(OSError):
                    conn.shutdown(socket.SHUT_RDWR)

        def _read_json_body(self) -> dict[str, object] | None:
            transfer = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in transfer:
                raw = _read_chunked_body(self.rfile)
            else:
                length_raw = self.headers.get("Content-Length")
                length = int(length_raw) if length_raw else 0
                raw = self.rfile.read(length) if length > 0 else b""
            if not raw:
                return None
            decoded = _object_of(json.loads, raw.decode("utf-8"))
            if _is_raw_dict(decoded):
                return {str(k): v for k, v in decoded.items()}
            return {"_value": decoded}

        def _handle_pause_if_requested(self, step: TurnStep, *, sent_first: bool) -> bool:
            if step.pause_after_first_delta and sent_first:
                state.stream_started.set()
                _ = state.release_event.wait(timeout=step.pause_timeout_seconds)
                return True
            return False

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/health":
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": {"type": "not_found", "message": path}})

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            try:
                body = self._read_json_body()
            except (ValueError, UnicodeDecodeError) as error:
                self._send_json(
                    400,
                    _anthropic_error_json(
                        ErrorSpec(400, "invalid_request_error", f"Invalid JSON: {error}")
                    ),
                )
                return
            state.record(
                RecordedRequest(
                    method="POST",
                    path=path,
                    headers=_redact_headers(list(self.headers.items())),
                    body=body,
                )
            )
            if path == "/v1/messages/count_tokens":
                self._send_json(200, {"input_tokens": 16})
                return
            if path == "/v1/messages":
                self._handle_anthropic_messages(body or {})
                return
            if path == "/v1/responses":
                self._handle_openai_responses(body or {})
                return
            if path == "/v1/chat/completions":
                self._handle_openai_chat(body or {})
                return
            self._send_json(
                404,
                _anthropic_error_json(ErrorSpec(404, "not_found_error", f"Unknown path: {path}")),
            )

        def _send_error(self, error: ErrorSpec, *, openai: bool) -> None:
            payload = _openai_error_json(error) if openai else _anthropic_error_json(error)
            headers = _error_headers(error)
            self._send_json(error.status_code, payload, headers or None)

        def _emit_extra_sse(self, step: TurnStep) -> bool:
            for event_name, payload in step.extra_sse_events:
                if not self._write_sse(event_name, payload):
                    return False
            return True

        def _handle_anthropic_messages(self, body: dict[str, object]) -> None:
            error = state.current_error()
            if error is not None:
                self._send_error(error, openai=False)
                return
            stream = bool(body.get("stream", False))
            if stream and state.should_drop_sse():
                self._start_sse()
                _ = self._write_sse(
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": "msg_dropped",
                            "type": "message",
                            "role": "assistant",
                            "model": state.scenario.model,
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 1, "output_tokens": 0},
                        },
                    },
                )
                self._drop_socket()
                return
            message_id, model, step, chunk_size = state.next_step()
            if step.error is not None:
                self._send_error(step.error, openai=False)
                return
            req_model = body.get("model")
            effective_model = req_model if isinstance(req_model, str) and req_model else model
            if not stream:
                self._send_json(200, _anthropic_message_json(message_id, effective_model, step))
                return
            self._stream_anthropic(message_id, effective_model, step, chunk_size)

        def _anthropic_start_block(self, index: int, block: ContentBlock) -> dict[str, object]:
            if block.kind == "thinking":
                return {"type": "thinking", "thinking": "", "signature": ""}
            if block.kind == "tool_use":
                return {
                    "type": "tool_use",
                    "id": block.tool_id or f"toolu_synth_{index:02d}",
                    "name": block.tool_name or "Bash",
                    "input": {},
                }
            return {"type": "text", "text": ""}

        def _after_anthropic_delta(
            self, step: TurnStep, delta_count: int, *, paused: bool
        ) -> tuple[bool, bool]:
            if delta_count == 1 and not self._emit_extra_sse(step):
                return False, paused
            if step.truncate_sse_after_deltas and delta_count >= step.truncate_sse_after_deltas:
                self._drop_socket()
                return False, paused
            if not paused:
                paused = self._handle_pause_if_requested(step, sent_first=True)
            return True, paused

        def _stream_anthropic_deltas(
            self,
            index: int,
            block: ContentBlock,
            step: TurnStep,
            chunk_size: int,
            *,
            paused: bool,
        ) -> tuple[bool, bool]:
            if block.kind == "tool_use":
                raw_input = json.dumps(block.tool_input or {}, ensure_ascii=False)
                for chunk in _split_chunks(raw_input, chunk_size):
                    delta = {"type": "input_json_delta", "partial_json": chunk}
                    if not self._write_sse(
                        "content_block_delta",
                        {"type": "content_block_delta", "index": index, "delta": delta},
                    ):
                        return False, paused
                return True, paused
            delta_key = "thinking" if block.kind == "thinking" else "text"
            delta_type = f"{delta_key}_delta"
            for delta_count, chunk in enumerate(_split_chunks(block.text, chunk_size), start=1):
                delta = {"type": delta_type, delta_key: chunk}
                if not self._write_sse(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": index, "delta": delta},
                ):
                    return False, paused
                ok, paused = self._after_anthropic_delta(step, delta_count, paused=paused)
                if not ok:
                    return False, paused
            if block.kind == "thinking":
                ok = self._write_sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "signature_delta", "signature": block.signature},
                    },
                )
                return ok, paused
            return True, paused

        def _stream_anthropic(
            self, message_id: str, model: str, step: TurnStep, chunk_size: int
        ) -> None:
            self._start_sse()
            if not self._write_sse(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": message_id,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": step.input_tokens, "output_tokens": 0},
                    },
                },
            ):
                return
            paused = False
            for index, block in enumerate(step.blocks):
                start_block = self._anthropic_start_block(index, block)
                if not self._write_sse(
                    "content_block_start",
                    {"type": "content_block_start", "index": index, "content_block": start_block},
                ):
                    return
                ok, paused = self._stream_anthropic_deltas(
                    index, block, step, chunk_size, paused=paused
                )
                if not ok:
                    return
                if not self._write_sse(
                    "content_block_stop",
                    {"type": "content_block_stop", "index": index},
                ):
                    return
            if not self._write_sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": step.stop_reason, "stop_sequence": None},
                    "usage": {"output_tokens": step.output_tokens},
                },
            ):
                return
            _ = self._write_sse("message_stop", {"type": "message_stop"})

        def _stream_openai_text_deltas(
            self,
            item_id: object,
            output_index: int,
            text: str,
            step: TurnStep,
            chunk_size: int,
            *,
            paused: bool,
        ) -> tuple[bool, bool]:
            for delta_count, chunk in enumerate(_split_chunks(text, chunk_size), start=1):
                if not self._write_sse(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "item_id": item_id,
                        "output_index": output_index,
                        "content_index": 0,
                        "delta": chunk,
                    },
                ):
                    return False, paused
                if delta_count == 1 and not self._emit_extra_sse(step):
                    return False, paused
                if step.truncate_sse_after_deltas and delta_count >= step.truncate_sse_after_deltas:
                    self._drop_socket()
                    return False, paused
                if not paused:
                    paused = self._handle_pause_if_requested(step, sent_first=True)
            return True, paused

        def _stream_openai_response_item(
            self,
            output_index: int,
            item: dict[str, object],
            step: TurnStep,
            chunk_size: int,
            *,
            paused: bool,
        ) -> tuple[bool, bool]:
            if not self._write_sse(
                "response.output_item.added",
                {"type": "response.output_item.added", "output_index": output_index, "item": item},
            ):
                return False, paused
            if item.get("type") == "message":
                raw_content = item.get("content")
                first_part = raw_content[0] if _is_raw_list(raw_content) and raw_content else None
                text = str(first_part["text"]) if _is_raw_dict(first_part) else ""
                ok, paused = self._stream_openai_text_deltas(
                    item["id"], output_index, text, step, chunk_size, paused=paused
                )
                if not ok:
                    return False, paused
                if not self._write_sse(
                    "response.output_text.done",
                    {
                        "type": "response.output_text.done",
                        "item_id": item["id"],
                        "output_index": output_index,
                        "content_index": 0,
                        "text": text,
                    },
                ):
                    return False, paused
            ok = self._write_sse(
                "response.output_item.done",
                {"type": "response.output_item.done", "output_index": output_index, "item": item},
            )
            return ok, paused

        def _stream_openai_responses(
            self, full: dict[str, object], step: TurnStep, chunk_size: int
        ) -> None:
            self._start_sse()
            if not self._write_sse(
                "response.created",
                {
                    "type": "response.created",
                    "response": {**full, "status": "in_progress", "output": []},
                },
            ):
                return
            raw_output = full["output"]
            if not _is_raw_list(raw_output):
                raise TypeError("OpenAI responses payload output must be a list")
            output_items: list[dict[str, object]] = [
                {str(k): v for k, v in entry.items()} for entry in raw_output if _is_raw_dict(entry)
            ]
            paused = False
            for output_index, item in enumerate(output_items):
                ok, paused = self._stream_openai_response_item(
                    output_index, item, step, chunk_size, paused=paused
                )
                if not ok:
                    return
            _ = self._write_sse(
                "response.completed",
                {"type": "response.completed", "response": full},
            )

        def _handle_openai_responses(self, body: dict[str, object]) -> None:
            error = state.current_error()
            if error is not None:
                self._send_error(error, openai=True)
                return
            stream = bool(body.get("stream", False))
            if stream and state.should_drop_sse():
                self._start_sse()
                _ = self._write_sse(
                    "response.created",
                    {
                        "type": "response.created",
                        "response": {"id": "resp_dropped", "status": "in_progress"},
                    },
                )
                self._drop_socket()
                return
            message_id, model, step, chunk_size = state.next_step()
            if step.error is not None:
                self._send_error(step.error, openai=True)
                return
            response_id = message_id.replace("msg_", "resp_")
            req_model = body.get("model")
            effective_model = req_model if isinstance(req_model, str) and req_model else model
            raw_tools = body.get("tools")
            prefer_exec = _is_raw_list(raw_tools) and any(
                _is_raw_dict(tool) and tool.get("name") == "exec_command" for tool in raw_tools
            )
            full = _openai_responses_json(
                response_id, effective_model, step, prefer_exec_command=prefer_exec
            )
            if not stream:
                self._send_json(200, full)
                return
            self._stream_openai_responses(full, step, chunk_size)

        def _write_chat_chunk(
            self,
            completion_id: str,
            model: str,
            delta: dict[str, object],
            *,
            finish_reason: str | None = None,
        ) -> bool:
            return self._write_sse(
                None,
                {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                },
            )

        def _stream_openai_chat(
            self, completion_id: str, model: str, step: TurnStep, chunk_size: int
        ) -> None:
            self._start_sse()
            thinking = _combined_thinking(step)
            if thinking and not self._write_chat_chunk(
                completion_id, model, {"role": "assistant", "reasoning_content": thinking}
            ):
                return
            paused = False
            chunks = [chunk for chunk in _split_chunks(_combined_text(step), chunk_size) if chunk]
            for delta_count, chunk in enumerate(chunks, start=1):
                if not self._write_chat_chunk(completion_id, model, {"content": chunk}):
                    return
                ok, paused = self._after_anthropic_delta(step, delta_count, paused=paused)
                if not ok:
                    return
            tool_calls = _openai_chat_tool_calls(step)
            if tool_calls and not self._write_chat_chunk(
                completion_id, model, {"tool_calls": tool_calls}
            ):
                return
            finish_reason = "tool_calls" if tool_calls else "stop"
            if not self._write_chat_chunk(completion_id, model, {}, finish_reason=finish_reason):
                return
            _ = self._write_sse(None, "[DONE]")

        def _handle_openai_chat(self, body: dict[str, object]) -> None:
            error = state.current_error()
            if error is not None:
                self._send_error(error, openai=True)
                return
            stream = bool(body.get("stream", False))
            if stream and state.should_drop_sse():
                self._start_sse()
                _ = self._write_chat_chunk(
                    "chatcmpl_dropped", state.scenario.model, {"role": "assistant"}
                )
                self._drop_socket()
                return
            message_id, model, step, chunk_size = state.next_step()
            if step.error is not None:
                self._send_error(step.error, openai=True)
                return
            completion_id = message_id.replace("msg_", "chatcmpl_")
            req_model = body.get("model")
            effective_model = req_model if isinstance(req_model, str) and req_model else model
            if not stream:
                self._send_json(200, _openai_chat_json(completion_id, effective_model, step))
                return
            self._stream_openai_chat(completion_id, effective_model, step, chunk_size)

    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    httpd.allow_reuse_address = True
    return httpd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the local Fake LLM HTTP/SSE server.")
    _ = parser.add_argument(
        "--scenario",
        default="multi_block_thinking",
        choices=sorted(SCENARIOS),
        help="Built-in synthetic scenario to serve.",
    )
    _ = parser.add_argument(
        "--port", type=int, default=0, help="TCP port (0 = ephemeral free port)."
    )
    args = parser.parse_args(argv, namespace=_CliArgs())
    with FakeLLMServer(args.scenario, port=args.port) as server:
        print(f"fake_llm listening on {server.base_url} (scenario={args.scenario})", flush=True)
        with contextlib.suppress(KeyboardInterrupt):
            while True:
                time.sleep(0.5)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
