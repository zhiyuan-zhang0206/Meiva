"""Embedding provider contract tests — the abstraction's hard gate.

The Gemini adapter's wire behavior is pinned exactly as it was before the
abstraction (endpoint, payload shape, auth header, single attempt under the
timeout, dim, shape validation) — these tests ARE the statement that
"Gemini adapter behavior is unchanged". The HTTP call is mocked
(`httpx.AsyncClient`), with a dummy API key. Deadline guards additionally
use a local trickling HTTP server.

Also verifies the provider declares the vector space (`dim` + `fingerprint`)
the storage layer consumes.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import threading
import time
from collections.abc import (
    Generator,
    Iterator,
)
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self, TypedDict, override

import httpx
import numpy as np
import pytest
from pydantic import BaseModel, Field, TypeAdapter

from base.embeddings.vectors import EmbeddingAPIError
from meiva_meta_harness.derived.memory_indexer.embeddings.gemini import (
    DIM,
    ENDPOINT,
    MODEL_ID,
    GeminiEmbeddingProvider,
)

TIMEOUT_S = 60.0
API_KEY = "test-gemini-key"


def build_provider(
    *,
    timeout_s: float = TIMEOUT_S,
    api_key: str | None = API_KEY,
    endpoint: str = ENDPOINT,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GeminiEmbeddingProvider:
    return GeminiEmbeddingProvider(
        timeout_s=timeout_s,
        api_key=api_key,
        endpoint=endpoint,
        transport=transport,
    )


_provider = build_provider


class _Part(BaseModel):
    text: str


class _Content(BaseModel):
    parts: list[_Part]


class _EmbedRequest(BaseModel):
    model: str
    content: _Content
    task_type: str = Field(alias="taskType")
    dimensions: int = Field(alias="outputDimensionality")


class _EmbedBody(BaseModel):
    requests: list[_EmbedRequest]


class _Call(TypedDict):
    url: str
    json: _EmbedBody
    headers: dict[str, str]
    timeout: float


class _FakeResponse(httpx.Response):
    """Buffered response with the real HTTPX status contract."""

    def __init__(self, payload: dict[str, object], *, status_code: int = 200) -> None:
        super().__init__(
            status_code,
            json=payload,
            request=httpx.Request("POST", ENDPOINT),
        )


class AsyncClient(httpx.AsyncBaseTransport):
    """Records requests across client instances."""

    def __init__(
        self,
        vectors: list[list[float]] | None = None,
        *,
        status_code: int = 200,
        response_body: dict[str, object] | None = None,
        enter_error: Exception | None = None,
        request_error: Exception | None = None,
        stage_calls: list[str] | None = None,
    ) -> None:
        self._vectors = vectors or []
        self._status_code = status_code
        self._response_body = response_body
        self._enter_error = enter_error
        self._request_error = request_error
        self._stage_calls = stage_calls
        self.calls: list[_Call] = []

    @override
    async def __aenter__(self) -> Self:
        if self._stage_calls is not None and self._enter_error is not None:
            self._stage_calls.append("client")
        if self._enter_error is not None:
            raise self._enter_error
        return self

    @override
    async def __aexit__(self, *args: object) -> None:
        return None

    def _build_response(
        self, url: str, payload: _EmbedBody, headers: dict[str, str], timeout: float
    ) -> httpx.Response:
        if self._stage_calls is not None and self._request_error is not None:
            self._stage_calls.append("request")
        if self._request_error is not None:
            raise self._request_error
        self.calls.append({"url": url, "json": payload, "headers": headers, "timeout": timeout})
        body: dict[str, object] = {"embeddings": [{"values": v} for v in self._vectors]}
        if self._response_body is not None:
            body = self._response_body
        return _FakeResponse(body, status_code=self._status_code)

    @override
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        timeout = TypeAdapter(dict[str, float]).validate_python(request.extensions["timeout"])[
            "read"
        ]
        payload = _EmbedBody.model_validate_json(request.content)
        return self._build_response(str(request.url), payload, dict(request.headers), timeout)


# ── provider surface (the contract) ───────────────────────────────────────


def test_embed_batch_shape() -> None:
    fake = AsyncClient(vectors=[[1.0] * DIM, [2.0] * DIM])
    result = _provider(transport=fake).embed_batch(["text1", "text2"])
    assert result.shape == (2, DIM)
    assert result.dtype == np.float32
    body = fake.calls[-1]["json"]
    assert [r.task_type for r in body.requests] == ["RETRIEVAL_DOCUMENT"] * 2


def test_embed_request_payload_and_auth() -> None:
    """Wire contract: endpoint, api-key header, per-text request shape."""
    fake = AsyncClient(vectors=[[1.0] * DIM])
    _provider(transport=fake).embed_batch(["hello world"])
    call = fake.calls[-1]
    assert call["url"] == ENDPOINT
    assert call["headers"]["x-goog-api-key"]  # non-empty key forwarded
    req = call["json"].requests[0]
    assert req.model == f"models/{MODEL_ID}"
    assert req.dimensions == DIM
    assert req.content.parts[0].text == "hello world"


def test_embed_http_error_status_fails_on_first_attempt() -> None:
    """A non-2xx response fails the single attempt without retrying."""
    fake = AsyncClient(vectors=[[1.0] * DIM], status_code=500)
    with pytest.raises(EmbeddingAPIError, match="Gemini embed failed"):
        _provider(transport=fake).embed_batch(["hello"])
    assert len(fake.calls) == 1


# meiva:note
# Missing key -> EmbeddingAPIError with actionable guidance, before any POST.
def test_embed_no_api_key_raises() -> None:
    # No key must mean no network attempt — this makes that observable.
    fake = AsyncClient(enter_error=AssertionError("must not enter client without an API key"))
    with pytest.raises(EmbeddingAPIError) as exc_info:
        _provider(api_key=None, transport=fake).embed_batch(["hello"])
    message = str(exc_info.value)
    assert "GEMINI_API_KEY" in message
    assert "credentials file" in message
    assert "--credentials-file" in message
    assert ".env" not in message
    assert fake.calls == []


def test_embed_client_construction_failure_wraps() -> None:
    """A modelled client transport failure becomes EmbeddingAPIError.

    Client construction failure is one failed call, not a programming error.
    """
    calls: list[str] = []
    fake = AsyncClient(
        enter_error=httpx.ConnectError("client init failed"),
        stage_calls=calls,
    )
    with pytest.raises(EmbeddingAPIError, match="client init failed"):
        _provider(transport=fake).embed_batch(["hello"])
    assert calls == ["client"]


@pytest.mark.parametrize("phase", ["client", "request"])
def test_unknown_http_stage_failure_propagates_without_retry(phase: str) -> None:
    failure = TypeError("local invariant failed")
    calls: list[str] = []
    fake = (
        AsyncClient(enter_error=failure, stage_calls=calls)
        if phase == "client"
        else AsyncClient(request_error=failure, stage_calls=calls)
    )
    provider = _provider(transport=fake)
    with pytest.raises(TypeError) as caught:
        provider.embed_batch(["hello"])
    assert caught.value is failure
    assert calls == [phase]


def test_embed_response_shape_mismatch_raises() -> None:
    fake = AsyncClient(vectors=[[1.0] * DIM] * 3)
    with pytest.raises(EmbeddingAPIError, match="unexpected shape"):
        _provider(transport=fake).embed_batch(["a", "b"])


def test_embed_malformed_response_raises() -> None:
    """Embedding entries missing `values` -> EmbeddingAPIError, not a crash."""

    fake = AsyncClient(response_body={"embeddings": [{"nope": []}]})
    with pytest.raises(EmbeddingAPIError, match="malformed"):
        _provider(transport=fake).embed_batch(["hello"])


@pytest.mark.parametrize(
    "usage", ["nope", {"promptTokenCount": "many"}, {"promptTokenCount": -1}, {}, None]
)
def test_unreadable_usage_keeps_the_vectors(
    usage: object, caplog: pytest.LogCaptureFixture
) -> None:
    fake = AsyncClient(
        response_body={"embeddings": [{"values": [1.0] * DIM}], "usageMetadata": usage}
    )
    with caplog.at_level("INFO"):
        assert _provider(transport=fake).embed_batch(["hello"]).shape == (1, DIM)
    [line] = [record for record in caplog.records if "embedded texts=1" in record.message]
    assert line.levelname == "WARNING"
    assert repr(usage) in line.message


def test_sync_embed_rejects_running_loop() -> None:
    """Fail with caller guidance before creating a coroutine or a client."""
    fake = AsyncClient(
        enter_error=AssertionError("running-loop guard must precede client construction")
    )

    async def invoke() -> None:
        with pytest.raises(RuntimeError, match="sync embedding provider API") as error:
            _provider(transport=fake).embed_batch(["hello"])
        assert type(error.value) is RuntimeError
        assert error.value.__cause__ is None
        message = str(error.value)
        assert "asyncio.to_thread or an executor" in message
        assert "embed_query_async" in message
        assert "batch embedding stays sync" in message
        assert fake.calls == []

    asyncio.run(invoke())


# ── local HTTP server ────────────────────────────────────────────────────────


@contextmanager
def embedding_server(
    *,
    compressed: bool = False,
    chunked: bool = False,
    drip: bool = True,
    error_status: int | None = None,
) -> Generator[tuple[str, list[float]]]:
    """Drip the body while every read gap stays below the timeout."""
    started: list[float] = []
    stop = threading.Event()
    body = json.dumps({"embeddings": [{"values": [1.0] * DIM}]}).encode()
    body = gzip.compress(body) if compressed else b" " * 40 + body
    prefix_size, read_gap = 40, 0.05
    chunks = (
        [body[i : i + 1] for i in range(prefix_size)] + [body[prefix_size:]]
        if drip
        else [body[i : i + 11] for i in range(0, len(body), 11)]
    )

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _reject(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "40")
            self.send_header("Retry-After", "7")
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(b"e")
                    self.wfile.flush()
                    if stop.wait(0.05):
                        return
            except (BrokenPipeError, ConnectionResetError):
                return  # Header-phase rejection closes the unread error body.

        def _write_body_chunks(self) -> None:
            for chunk in chunks:
                if chunked:
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
                if drip and stop.wait(read_gap):
                    return
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            started.append(time.monotonic())
            if error_status is not None and len(started) == 1:
                self._reject(error_status)
                return
            self.send_response(200)
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self._write_body_chunks()
            except (BrokenPipeError, ConnectionResetError):
                return  # Expected when the client cancels the attempt.

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/embed", started
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.fixture
def trickle_server() -> Iterator[tuple[str, list[float]]]:
    with embedding_server() as server:
        yield server


@pytest.mark.parametrize("body", [b"<html>busy</html>", b"\xff\xfe", b""])
def test_a_success_status_without_json_is_an_embedding_error(body: bytes) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, content=body))
    with pytest.raises(EmbeddingAPIError, match="malformed embed response"):
        build_provider(transport=transport).embed_batch(["note"])


@pytest.mark.parametrize("value", [0.0, 1e39])
def test_a_document_vector_that_cannot_be_ranked_is_an_embedding_error(value: float) -> None:
    transport = AsyncClient([[1.0] * DIM, [value] * DIM])
    with pytest.raises(EmbeddingAPIError, match="zero or non-finite"):
        build_provider(transport=transport).embed_batch(["good", "bad"])


def test_a_lone_surrogate_is_sent_as_a_question_mark() -> None:
    transport = AsyncClient([[1.0] * DIM])
    build_provider(transport=transport).embed_batch(["a \ud800 b \U0001f600"])
    sent = transport.calls[0]["json"].requests[0].content.parts[0].text
    assert sent == "a ? b \U0001f600"
