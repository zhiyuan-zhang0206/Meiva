"""Single-hop `POST /v1/search_text` client, freshness checks, and explicit skip on failure."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx
import pytest

from base.api_contracts.memory_search import memory_content_hash
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.memory import (
    SemanticMemory,
    search_memory,
    semantic_memory,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig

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


def test_no_memory_search_uri_disables_semantic_recall() -> None:
    assert semantic_memory(None) is None
    assert semantic_memory("   ") is None


def test_service_address_is_normalized() -> None:
    configured = semantic_memory("http://h:1/")
    assert configured == SemanticMemory("http://h:1")


def test_host_json_uri_enables_semantic_recall() -> None:
    host = HostConfig(
        node="mini",
        cluster="cluster",
        agents=[],
        port=18281,
        memory_search_uri="http://127.0.0.1:19531/",
    )
    memory = semantic_memory(host.memory_search_uri, cluster_token="t" * 40)
    assert memory == SemanticMemory("http://127.0.0.1:19531", cluster_token="t" * 40)


async def test_search_text_single_hop_overfetches_and_refills_past_stale_and_escaping_hits(
    tmp_path: Path,
) -> None:
    root, hashes = _notes(tmp_path)
    seen: list[httpx.Request] = []
    token = "t" * 40

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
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
                "score": 0.88,
            },
        ]
        return httpx.Response(200, json={"hits": hits, "embedding_space": _SPACE})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        rows = await search_memory(
            root,
            "http://10.20.30.40:19531",
            "vector recall",
            k=1,
            http_client=client,
            cluster_token=token,
        )
    assert len(seen) == 1
    req = seen[0]
    assert str(req.url) == "http://10.20.30.40:19531/v1/search_text"
    assert req.headers["Authorization"] == f"Bearer {token}"
    assert json.loads(req.content) == {"query": "vector recall", "k": 2}
    assert len(rows) == 1
    assert rows[0]["path"] == "notes/beta.md"
    assert rows[0]["content_hash"] == hashes["notes/beta.md"]
    assert rows[0]["embedding_space"] == _SPACE
    assert rows[0]["score"] == 0.88


@pytest.mark.parametrize("status", [401, 409, 500, 503])
async def test_non_200_response_skips_without_local_keyword_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    root, _ = _notes(tmp_path)

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"detail": "boom"})

    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            rows = await search_memory(
                root, "http://127.0.0.1:19531", "embeddings", k=3, http_client=client
            )
    assert rows == []
    assert any(
        "memory_search skipped (reason=http_status)" in rec.message for rec in caplog.records
    )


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
