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
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

if __package__ in (None, ""):
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from scripts.harness_lab.fake_llm_protocol import (
    ProviderKind,
    SseEvent,
    TurnRequest,
    build_turn_reply,
    dropped_sse_event,
    error_response,
    format_sse,
    is_raw_dict,
    redact_headers,
)
from scripts.harness_lab.scenarios import (
    SCENARIOS,
    ErrorSpec,
    Scenario,
    TurnStep,
    get_scenario,
)


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    """One HTTP request observed by `FakeLLMServer` (auth headers redacted)."""

    method: str
    path: str
    headers: dict[str, str]
    body: dict[str, object] | None


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


class _CliArgs(argparse.Namespace):
    scenario: str
    port: int

    def __init__(self) -> None:
        super().__init__()
        self.scenario = "multi_block_thinking"
        self.port = 0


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
            _ = self.wfile.write(raw)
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
                _ = self.wfile.write(format_sse(event, payload))
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        def _drop_socket(self) -> None:
            self.close_connection = True
            attrs = _object_of(vars, self)
            conn = attrs.get("connection") if is_raw_dict(attrs) else None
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
            if is_raw_dict(decoded):
                return {str(k): v for k, v in decoded.items()}
            return {"_value": decoded}

        def _handle_pause_if_requested(self, step: TurnStep, *, sent_first: bool) -> bool:
            if step.pause_after_first_delta and sent_first:
                state.stream_started.set()
                _ = state.release_event.wait(timeout=step.pause_timeout_seconds)
                return True
            return False

        def _send_error(self, error: ErrorSpec, *, openai: bool) -> None:
            status_code, payload, headers = error_response(error, openai=openai)
            self._send_json(status_code, payload, headers)

        def _emit_extra_sse(self, step: TurnStep) -> bool:
            for event_name, payload in step.extra_sse_events:
                if not self._write_sse(event_name, payload):
                    return False
            return True

        def _after_delta(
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

        def _stream_events(self, events: Iterable[SseEvent], step: TurnStep) -> None:
            self._start_sse()
            paused = False
            for frame in events:
                if not self._write_sse(frame.event, frame.payload):
                    return
                if frame.delta_count > 0:
                    ok, paused = self._after_delta(step, frame.delta_count, paused=paused)
                    if not ok:
                        return

        def _drop_with_event(self, frame: SseEvent) -> None:
            self._start_sse()
            _ = self._write_sse(frame.event, frame.payload)
            self._drop_socket()

        def _handle_turn(self, provider: ProviderKind, body: dict[str, object]) -> None:
            openai = provider != "anthropic"
            error = state.current_error()
            if error is not None:
                self._send_error(error, openai=openai)
                return
            stream = bool(body.get("stream", False))
            if stream and state.should_drop_sse():
                self._drop_with_event(dropped_sse_event(provider, state.scenario.model))
                return
            message_id, model, step, chunk_size = state.next_step()
            if step.error is not None:
                self._send_error(step.error, openai=openai)
                return
            reply = build_turn_reply(
                TurnRequest(
                    provider=provider,
                    message_id=message_id,
                    body=body,
                    step=step,
                    default_model=model,
                    chunk_size=chunk_size,
                )
            )
            if isinstance(reply, dict):
                self._send_json(200, reply)
                return
            self._stream_events(reply, step)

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
                self._send_error(
                    ErrorSpec(400, "invalid_request_error", f"Invalid JSON: {error}"),
                    openai=False,
                )
                return
            state.record(
                RecordedRequest(
                    method="POST",
                    path=path,
                    headers=redact_headers(list(self.headers.items())),
                    body=body,
                )
            )
            if path == "/v1/messages/count_tokens":
                self._send_json(200, {"input_tokens": 16})
                return
            if path == "/v1/messages":
                self._handle_turn("anthropic", body or {})
                return
            if path == "/v1/responses":
                self._handle_turn("openai_responses", body or {})
                return
            if path == "/v1/chat/completions":
                self._handle_turn("openai_chat", body or {})
                return
            self._send_error(
                ErrorSpec(404, "not_found_error", f"Unknown path: {path}"),
                openai=False,
            )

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
