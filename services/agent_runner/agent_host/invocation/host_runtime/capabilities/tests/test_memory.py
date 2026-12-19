"""Semantic recall for the host `memory_search` tool: embed, ask the vector service, restore passages."""

from __future__ import annotations

from pathlib import Path

import httpx
from pydantic import BaseModel

from services.agent_runner.agent_host.invocation.host_runtime.capabilities.memory import (
    DEFAULT_MEMORY_SEARCH_URI,
    SemanticMemory,
    embedding_locator,
    search_memory,
    semantic_memory,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import NodeConfig
from services.derived.memory_indexer.backends.base import EMBEDDING_SPACE_HEADER
from services.derived.memory_indexer.embeddings.embeddinggemma import (
    DIM,
    EmbeddingGemmaConfig,
    fingerprint_for_revision,
)

_REVISION = "a" * 40
_MODEL = "gemma"
_ENDPOINT = "http://127.0.0.1:9/v1/embeddings"


def _env(**extra: str) -> dict[str, str]:
    return {
        "MEIVA_EMBEDDINGGEMMA_ENDPOINT": _ENDPOINT,
        "MEIVA_EMBEDDINGGEMMA_MODEL": _MODEL,
        "MEIVA_EMBEDDINGGEMMA_REVISION": _REVISION,
        **extra,
    }


def _notes(tmp_path: Path) -> Path:
    root = tmp_path / "memory"
    (root / "notes").mkdir(parents=True)
    _ = (root / "notes" / "alpha.md").write_text(
        "---\ntitle: Alpha Note\ndescription: About vector recall\ntags: [recall, vectors]\n---\n"
        "Body paragraph about embeddings.\n",
        encoding="utf-8",
    )
    return root


class _Embed(BaseModel):
    input: list[str]


def _service(root: Path, seen: list[httpx.Request], *, status: int = 200) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/embeddings":
            body = _Embed.model_validate_json(request.content)
            vector = [1.0] + [0.0] * (DIM - 1)
            data = [{"index": i, "embedding": vector} for i in range(len(body.input))]
            return httpx.Response(200, json={"model": _MODEL, "data": data})
        hits = [
            {
                "path": str(root / "notes" / "alpha.md"),
                "kind": "desc",
                "chunk_idx": 0,
                "score": 0.83,
            },
            {"path": "/etc/passwd", "kind": "body", "chunk_idx": 0, "score": 0.5},
        ]
        return httpx.Response(status, json={"hits": hits})

    return httpx.MockTransport(handle)


def _semantic(transport: httpx.MockTransport) -> SemanticMemory:
    config = EmbeddingGemmaConfig(_ENDPOINT, _MODEL, _REVISION)
    return SemanticMemory("http://127.0.0.1:19531", config, transport=transport)


def test_no_embedding_configuration_disables_semantic_recall() -> None:
    assert semantic_memory(None, locator=None) is None
    assert embedding_locator({}) is None
    assert embedding_locator({"MEIVA_EMBEDDINGGEMMA_ENDPOINT": _ENDPOINT}) is None
    assert (
        semantic_memory(
            None, locator=embedding_locator(_env(MEIVA_EMBEDDINGGEMMA_REVISION="short"))
        )
        is None
    )


def test_service_address_prefers_config_then_the_local_default() -> None:
    locator = embedding_locator(_env())
    assert semantic_memory("http://h:1", locator=locator) == semantic_memory(
        "http://h:1", locator=locator
    )
    configured = semantic_memory("http://h:1", locator=locator)
    assert configured is not None and configured.uri == "http://h:1"
    default = semantic_memory(None, locator=locator)
    assert default is not None and default.uri == DEFAULT_MEMORY_SEARCH_URI


def test_host_launch_environment_locator_and_host_json_uri_enable_semantic_recall(
    tmp_path: Path,
) -> None:
    launch_env = _env(MEIVA_EMBEDDINGGEMMA_API_KEY="secret-fixture")
    host = NodeConfig(
        node="mini",
        cluster="cluster",
        agents=[],
        port=18281,
        local_token_file=tmp_path / "token",
        memory_search_uri="http://127.0.0.1:19531/",
    )
    memory = semantic_memory(
        host.memory_search_uri,
        locator=embedding_locator(launch_env),
        api_key="secret-fixture",
    )
    assert memory == SemanticMemory(
        "http://127.0.0.1:19531",
        EmbeddingGemmaConfig(_ENDPOINT, _MODEL, _REVISION, "secret-fixture"),
    )


async def test_semantic_hits_carry_passage_tags_and_score_inside_the_vault(tmp_path: Path) -> None:
    root = _notes(tmp_path)
    seen: list[httpx.Request] = []
    rows = await search_memory(
        root, None, "vector recall", k=3, semantic=_semantic(_service(root, seen))
    )
    assert len(rows) == 1
    assert rows[0]["path"] == "notes/alpha.md"
    assert rows[0]["title"] == "Alpha Note"
    assert rows[0]["score"] == 0.83
    assert rows[0]["tags"] == ["recall", "vectors"]
    assert rows[0]["description"] == "About vector recall"
    assert rows[0]["snippet"] == "About vector recall"
    search = seen[-1]
    assert search.url.path == "/v1/search"
    assert search.headers[EMBEDDING_SPACE_HEADER] == fingerprint_for_revision(_REVISION)


async def test_a_refusing_service_falls_back_to_the_local_markdown_scan(tmp_path: Path) -> None:
    root = _notes(tmp_path)
    rows = await search_memory(
        root, None, "embeddings", k=3, semantic=_semantic(_service(root, [], status=409))
    )
    assert [row["path"] for row in rows] == ["notes/alpha.md"]
    assert "tags" not in rows[0]


async def test_an_unreachable_service_falls_back_to_the_local_scan(tmp_path: Path) -> None:
    root = _notes(tmp_path)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    rows = await search_memory(
        root, None, "embeddings", k=3, semantic=_semantic(httpx.MockTransport(refuse))
    )
    assert [row["path"] for row in rows] == ["notes/alpha.md"]
