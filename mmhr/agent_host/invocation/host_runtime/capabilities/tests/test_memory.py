"""Two-stage `memory-search` client, freshness checks, and explicit skip on failure."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx
import pytest

from base.api_contracts.host.capabilities.memory_search import (
    MemoryContextBlock,
    memory_content_hash,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from mmhr.agent_host.invocation.host_runtime.capabilities.memory import (
    search_memory,
)

_SPACE = "gemini:gemini-embedding-2:dim=3072"


def _notes(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "memory"
    (root / "notes").mkdir(parents=True)
    alpha = (
        "---\ntitle: Alpha Note\ndescription: About vector recall\ntags: [recall, vectors]\n---\n"
        "Body paragraph about embeddings.\n"
    )
    beta = "# Beta Note\nFresh replacement hit.\n"
    _ = (root / "notes" / "alpha.md").write_text(alpha, encoding="utf-8")
    _ = (root / "notes" / "beta.md").write_text(beta, encoding="utf-8")
    return root, {
        "notes/alpha.md": memory_content_hash(alpha),
        "notes/beta.md": memory_content_hash(beta),
    }


async def test_two_stage_search_overfetches_refills_and_reranks(tmp_path: Path) -> None:
    root, hashes = _notes(tmp_path)
    seen: list[httpx.Request] = []
    token = "t" * 40
    ctx = (MemoryContextBlock(path="notes/prior.md", snippet="already covered"),)

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/search_text":
            hits = [
                {
                    "path": "/etc/passwd",
                    "content_hash": "bad",
                    "kind": "body",
                    "chunk_idx": 0,
                    "score": 0.99,
                },
                {
                    "path": "../secret.md",
                    "content_hash": "bad",
                    "kind": "body",
                    "chunk_idx": 0,
                    "score": 0.98,
                },
                {
                    "path": "notes/alpha.md",
                    "content_hash": "0" * 64,
                    "kind": "desc",
                    "chunk_idx": 0,
                    "score": 0.95,
                },
                {
                    "path": "notes/beta.md",
                    "content_hash": hashes["notes/beta.md"],
                    "kind": "body",
                    "chunk_idx": 0,
                    "score": 0.42,
                },
            ]
            return httpx.Response(200, json={"hits": hits, "embedding_space": _SPACE})
        assert request.url.path == "/v1/rerank"
        body = object_of(json.loads, request.content)
        assert is_object_dict(body)
        assert body["purpose"] == "search"
        assert body["context_blocks"] == [{"path": "notes/prior.md", "snippet": "already covered"}]
        candidates = body["candidates"]
        assert is_object_list(candidates)
        candidate_paths: list[object] = []
        for candidate in candidates:
            assert is_object_dict(candidate)
            candidate_paths.append(candidate["path"])
        assert candidate_paths == ["notes/beta.md"]
        return httpx.Response(
            200,
            json={"hits": [{"path": "notes/beta.md", "score": 0.88, "cosine": 0.42}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        rows = await search_memory(
            root,
            "http://10.20.30.40:19531",
            "vector recall",
            k=1,
            purpose="search",
            context_blocks=ctx,
            http_client=client,
            cluster_token=token,
        )
    assert [req.url.path for req in seen] == ["/v1/search_text", "/v1/rerank"]
    assert all(req.headers["Authorization"] == f"Bearer {token}" for req in seen)
    assert json.loads(seen[0].content) == {
        "query": "vector recall",
        "k": 40,
        "exclude": [],
    }
    assert len(rows) == 1
    assert rows[0]["path"] == "notes/beta.md"
    assert rows[0]["content_hash"] == hashes["notes/beta.md"]
    assert rows[0]["embedding_space"] == _SPACE
    assert rows[0]["score"] == 0.88
    assert rows[0]["cosine"] == 0.42


async def test_non_200_response_skips_without_local_keyword_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root, _ = _notes(tmp_path)

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "boom"})

    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            rows = await search_memory(
                root, "http://127.0.0.1:19531", "embeddings", k=3, http_client=client
            )
    assert rows == []
    assert any(
        "memory_search skipped (reason=http_status)" in rec.message for rec in caplog.records
    )


async def test_rerank_failure_and_timeout_skip_without_cosine_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root, hashes = _notes(tmp_path)

    def stage1_ok_rerank_503(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search_text":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "path": "notes/beta.md",
                            "content_hash": hashes["notes/beta.md"],
                            "kind": "body",
                            "chunk_idx": 0,
                            "score": 0.90,
                        }
                    ],
                    "embedding_space": _SPACE,
                },
            )
        return httpx.Response(503, json={"detail": "decision down"})

    def stage1_ok_rerank_timeout(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search_text":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "path": "notes/beta.md",
                            "content_hash": hashes["notes/beta.md"],
                            "kind": "body",
                            "chunk_idx": 0,
                            "score": 0.90,
                        }
                    ],
                    "embedding_space": _SPACE,
                },
            )
        raise httpx.ReadTimeout("rerank timed out", request=request)

    def stage1_ok_rerank_unknown_path(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search_text":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "path": "notes/beta.md",
                            "content_hash": hashes["notes/beta.md"],
                            "kind": "body",
                            "chunk_idx": 0,
                            "score": 0.90,
                        }
                    ],
                    "embedding_space": _SPACE,
                },
            )
        return httpx.Response(
            200,
            json={"hits": [{"path": "notes/invented.md", "score": 0.99, "cosine": 0.90}]},
        )

    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(transport=httpx.MockTransport(stage1_ok_rerank_503)) as client:
            assert (
                await search_memory(
                    root, "http://127.0.0.1:19531", "embeddings", k=3, http_client=client
                )
                == []
            )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(stage1_ok_rerank_timeout)
        ) as client:
            assert (
                await search_memory(
                    root, "http://127.0.0.1:19531", "embeddings", k=3, http_client=client
                )
                == []
            )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(stage1_ok_rerank_unknown_path)
        ) as client:
            assert (
                await search_memory(
                    root, "http://127.0.0.1:19531", "embeddings", k=3, http_client=client
                )
                == []
            )
    messages = [rec.message for rec in caplog.records]
    assert any("reason=rerank_http_status" in m for m in messages)
    assert any("reason=rerank_timeout" in m for m in messages)
    assert any("reason=rerank_invalid_response" in m for m in messages)


async def test_timeout_and_unreachable_skip_without_local_keyword_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root, _ = _notes(tmp_path)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
            assert (
                await search_memory(
                    root, "http://127.0.0.1:19531", "embeddings", k=3, http_client=client
                )
                == []
            )
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
            assert (
                await search_memory(
                    root, "http://127.0.0.1:19531", "embeddings", k=3, http_client=client
                )
                == []
            )
        assert await search_memory(root, None, "embeddings", k=3) == []
    messages = [rec.message for rec in caplog.records]
    assert any("reason=timeout" in m for m in messages)
    assert any("reason=unreachable" in m for m in messages)
    assert any("reason=not_configured" in m for m in messages)
