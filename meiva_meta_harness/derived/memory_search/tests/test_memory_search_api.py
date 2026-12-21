from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import numpy as np
import pytest
from fastapi.testclient import TestClient

from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from meiva_meta_harness.derived.memory_search.app import build_app
from meiva_meta_harness.derived.memory_search.store import MemoryStore

_DIM = 8
_FP = "test:gemini:dim=8"
_MAX_BATCH_ROWS = 6


def _vec(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_normal(_DIM).astype(np.float32)


def _store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "vectors.npz", dim=_DIM, fingerprint=_FP)


def _client(tmp_path: Path) -> TestClient:
    return TestClient(
        build_app(_store(tmp_path), _MAX_BATCH_ROWS, embedding_dim=_DIM),
        headers={"x-meiva-embedding-space": _FP},
        client=("127.0.0.1", 50000),
    )


def _upsert_body(path: str, seed: int, *, mtime: float = 1.0) -> dict[str, object]:
    return {
        "path": path,
        "mtime": mtime,
        "content_hash": f"hash-{seed}",
        "kind": "body",
        "chunk_idx": 0,
        "vector": _vec(seed).tolist(),
    }


def test_healthz(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert client.get("/healthz").json() == {"status": "ok"}


def test_upsert_delete_meta_roundtrip(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert (
            client.post(
                "/v1/upsert",
                json={
                    "path": "a.md",
                    "mtime": 1.0,
                    "content_hash": "ha",
                    "kind": "body",
                    "chunk_idx": 0,
                    "vector": _vec(0).tolist(),
                },
            ).status_code
            == 200
        )
        assert client.get("/v1/meta").json() == {"a.md": [1.0, "ha", _FP]}
        assert client.post("/v1/delete", json={"path": "a.md"}).status_code == 200
        assert client.get("/v1/meta").json() == {}


def test_delete_stale_batch_removes_tail_and_persists(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        for idx in range(3):
            client.post(
                "/v1/upsert",
                json=_upsert_body("a.md", idx, mtime=1.0) | {"chunk_idx": idx},
            )
        assert client.get("/stats").json()["rows"] == 3
        resp = client.post(
            "/v1/delete_stale_batch",
            json={"entries": [{"path": "a.md", "kind_limits": {"body": 1}}]},
        )
        assert resp.status_code == 200
        assert client.get("/stats").json()["rows"] == 1
        assert client.get("/v1/meta").json() == {"a.md": [1.0, "hash-0", _FP]}

        from meiva_meta_harness.derived.memory_search.store import MemoryStore as _Store

        reloaded = _Store(tmp_path / "vectors.npz", dim=_DIM, fingerprint=_FP)
        reloaded.load()
        assert len(reloaded) == 1


def test_search_returns_ordered_hits(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        ones = np.ones(_DIM, dtype=np.float32)
        for path, vector in [("a.md", ones), ("b.md", -ones)]:
            assert (
                client.post(
                    "/v1/upsert",
                    json={
                        "path": path,
                        "mtime": 1.0,
                        "content_hash": "h",
                        "kind": "body",
                        "chunk_idx": 0,
                        "vector": vector.tolist(),
                    },
                ).status_code
                == 200
            )
        body = client.post("/v1/search", json={"vector": ones.tolist(), "k": 5}).json()
        assert [
            (h["path"], h["kind"], h["chunk_idx"], h["content_hash"]) for h in body["hits"]
        ] == [
            ("a.md", "body", 0, "h"),
            ("b.md", "body", 0, "h"),
        ]
        assert body["hits"][0]["score"] == pytest.approx(1.0)
        assert body["hits"][1]["score"] == pytest.approx(-1.0)
        assert set(body) == {"hits"}


def test_search_honors_chunks_per_path(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        axis = np.eye(_DIM, dtype=np.float32)
        for path, idx, vector in [
            ("long.md", 0, axis[0]),
            ("long.md", 1, axis[1]),
            ("long.md", 2, axis[2]),
            ("other.md", 0, axis[3]),
        ]:
            assert (
                client.post(
                    "/v1/upsert",
                    json={
                        "path": path,
                        "mtime": 1.0,
                        "content_hash": "h",
                        "kind": "body",
                        "chunk_idx": idx,
                        "vector": vector.tolist(),
                    },
                ).status_code
                == 200
            )
        query = (1.0 * axis[0] + 0.7 * axis[1] + 0.2 * axis[2] + 0.85 * axis[3]).tolist()
        body = client.post(
            "/v1/search", json={"vector": query, "k": 5, "chunks_per_path": 2}
        ).json()
        assert [(h["path"], h["chunk_idx"]) for h in body["hits"]] == [
            ("long.md", 0),
            ("other.md", 0),
            ("long.md", 1),
        ]
        assert (
            client.post(
                "/v1/search", json={"vector": query, "k": 5, "chunks_per_path": 0}
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/v1/search", json={"vector": query, "k": 5, "chunks_per_path": 11}
            ).status_code
            == 422
        )


def test_upsert_persists_before_ack(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        ones = np.ones(_DIM, dtype=np.float32)
        assert (
            client.post(
                "/v1/upsert",
                json={
                    "path": "a.md",
                    "mtime": 1.0,
                    "content_hash": "ha",
                    "kind": "body",
                    "chunk_idx": 0,
                    "vector": ones.tolist(),
                },
            ).status_code
            == 200
        )
    fresh = _store(tmp_path)
    fresh.load()
    assert fresh.all_meta() == {"a.md": (1.0, "ha", _FP)}
    assert [hit.path for hit in fresh.search_topk(ones, k=5)] == ["a.md"]


def test_upsert_batch_persists_all_rows_before_ack(tmp_path: Path) -> None:
    rows = [_upsert_body("batch-a.md", 0), _upsert_body("batch-b.md", 1)]
    with _client(tmp_path) as client:
        assert client.post("/v1/upsert_batch", json={"rows": rows}).json() == {"status": "ok"}

    fresh = _store(tmp_path)
    fresh.load()
    assert fresh.all_meta() == {
        "batch-a.md": (1.0, "hash-0", _FP),
        "batch-b.md": (1.0, "hash-1", _FP),
    }
    assert len(fresh) == 2


def test_upsert_batch_matches_sequential_endpoints(tmp_path: Path) -> None:
    rows = [_upsert_body("a.md", 0), _upsert_body("b.md", 1), _upsert_body("c.md", 2)]
    with _client(tmp_path / "sequential") as sequential, _client(tmp_path / "batched") as batched:
        for row in rows:
            assert sequential.post("/v1/upsert", json=row).status_code == 200
        assert batched.post("/v1/upsert_batch", json={"rows": rows}).status_code == 200

        assert batched.get("/v1/meta").json() == sequential.get("/v1/meta").json()
        query = {"vector": _vec(0).tolist(), "k": 10}
        assert (
            batched.post("/v1/search", json=query).json()
            == sequential.post("/v1/search", json=query).json()
        )
        stats = [client.get("/stats").json() for client in (sequential, batched)]
        assert [entry["rows"] for entry in stats] == [3, 3]
        assert all(entry["last_save_seconds"] >= 0.0 for entry in stats)


def test_upsert_batch_saves_once_while_single_upserts_save_each_row(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    rows = [_upsert_body(f"{idx}.md", idx) for idx in range(5)]
    with TestClient(
        build_app(store, _MAX_BATCH_ROWS, embedding_dim=_DIM),
        headers={"x-meiva-embedding-space": _FP},
        client=("127.0.0.1", 50000),
    ) as client:
        assert client.post("/v1/upsert_batch", json={"rows": rows}).status_code == 200
        assert store.saves == 1
        for row in rows:
            assert client.post("/v1/upsert", json=row).status_code == 200
        assert store.saves == 1 + len(rows)


def test_batch_rows_cap_is_the_one_the_app_was_built_with(tmp_path: Path) -> None:
    rows = [_upsert_body(f"{idx}.md", idx) for idx in range(3)]
    empty_limits: dict[str, int] = {}
    entries = [{"path": row["path"], "kind_limits": empty_limits} for row in rows]
    with TestClient(
        build_app(_store(tmp_path), 2, embedding_dim=_DIM),
        headers={"x-meiva-embedding-space": _FP},
        client=("127.0.0.1", 50000),
    ) as small:
        assert small.post("/v1/upsert_batch", json={"rows": rows}).status_code == 422
        assert small.post("/v1/delete_stale_batch", json={"entries": entries}).status_code == 422
    with TestClient(
        build_app(_store(tmp_path), 3, embedding_dim=_DIM),
        headers={"x-meiva-embedding-space": _FP},
        client=("127.0.0.1", 50000),
    ) as exact:
        assert exact.post("/v1/upsert_batch", json={"rows": rows}).status_code == 200
        assert exact.post("/v1/delete_stale_batch", json={"entries": entries}).status_code == 200


def test_upsert_batch_rejects_empty_oversized_and_wrong_dim(tmp_path: Path) -> None:
    row = _upsert_body("a.md", 0)
    bad_dim = {**row, "vector": [0.0] * (_DIM - 1)}
    with _client(tmp_path) as client:
        assert client.post("/v1/upsert_batch", json={"rows": []}).status_code == 422
        assert (
            client.post(
                "/v1/upsert_batch", json={"rows": [row] * (_MAX_BATCH_ROWS + 1)}
            ).status_code
            == 422
        )
        response = client.post("/v1/upsert_batch", json={"rows": [row, bad_dim]})
        assert response.status_code == 422
        assert response.json()["detail"] == f"embedding shape ({_DIM - 1},) != ({_DIM},)"


def test_stats_empty_fresh_store(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert client.get("/stats").json() == {"rows": 0, "last_save_seconds": None}


def test_stats_after_upsert(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        for path, seed in [("a.md", 0), ("b.md", 1)]:
            assert (
                client.post(
                    "/v1/upsert",
                    json={
                        "path": path,
                        "mtime": 1.0,
                        "content_hash": "h",
                        "kind": "body",
                        "chunk_idx": 0,
                        "vector": _vec(seed).tolist(),
                    },
                ).status_code
                == 200
            )
        body = client.get("/stats").json()
        assert body["rows"] == 2
        assert isinstance(body["last_save_seconds"], float)
        assert body["last_save_seconds"] >= 0.0
        assert client.post("/v1/delete", json={"path": "a.md"}).status_code == 200
        assert client.get("/stats").json()["rows"] == 1


def test_emit_memory_search_stats(emitted_events: EmittedEvents) -> None:
    import meiva_meta_harness.derived.memory_search.app as app_module

    app_module.emit_memory_search_stats(5, None)
    app_module.emit_memory_search_stats(5, 0.25)
    assert [(event.category, event.event_name, event.attributes) for event in emitted_events] == [
        ("telemetry", "memory_search_stats", {"rows": 5}),
        ("telemetry", "memory_search_stats", {"rows": 5, "last_save_seconds": 0.25}),
    ]


def test_upsert_rejects_wrong_dim_vector(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        resp = client.post(
            "/v1/upsert",
            json={
                "path": "a.md",
                "mtime": 1.0,
                "content_hash": "h",
                "kind": "body",
                "chunk_idx": 0,
                "vector": [0.0] * 7,
            },
        )
        assert resp.status_code == 422


def test_upsert_rejects_oversized_vector(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        resp = client.post(
            "/v1/upsert",
            json={
                "path": "a.md",
                "mtime": 1.0,
                "content_hash": "h",
                "kind": "body",
                "chunk_idx": 0,
                "vector": [0.0] * (_DIM + 1),
            },
        )
        assert resp.status_code == 422


def test_search_rejects_oversized_vector_and_bad_k(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert (
            client.post("/v1/search", json={"vector": [0.0] * (_DIM + 1), "k": 5}).status_code
            == 422
        )
        assert client.post("/v1/search", json={"vector": [0.0] * _DIM, "k": 0}).status_code == 422
        assert (
            client.post("/v1/search", json={"vector": [0.0] * _DIM, "k": 1001}).status_code == 422
        )


@pytest.mark.parametrize("fingerprint", [None, "different-space"])
def test_space_mismatch_rejects_same_width_search_and_write(
    tmp_path: Path, fingerprint: str | None
) -> None:
    headers = {} if fingerprint is None else {"x-meiva-embedding-space": fingerprint}
    with TestClient(
        build_app(_store(tmp_path), _MAX_BATCH_ROWS, embedding_dim=_DIM),
        client=("127.0.0.1", 50000),
    ) as client:
        assert (
            client.post(
                "/v1/search", headers=headers, json={"vector": _vec(1).tolist(), "k": 1}
            ).status_code
            == 409
        )
        assert (
            client.post("/v1/upsert", headers=headers, json=_upsert_body("wrong.md", 1)).status_code
            == 409
        )
        assert client.get("/stats").json()["rows"] == 0


@pytest.mark.parametrize(
    "path", ["/search", "/upsert", "/upsert_batch", "/delete", "/delete_stale_batch"]
)
def test_legacy_clients_have_no_mutating_or_query_route(tmp_path: Path, path: str) -> None:
    with _client(tmp_path) as client:
        assert client.post(path, json={}).status_code == 404
        assert client.get("/meta").status_code == 404
        assert client.get("/stats").json()["rows"] == 0


def test_reads_keep_serving_the_committed_snapshot_during_save(tmp_path: Path) -> None:
    replacing = Event()
    release = Event()

    def slow_replace(source: Path, target: Path) -> None:
        if target.exists():
            replacing.set()
            if not release.wait(5):
                raise TimeoutError("test did not release the writer")
        _ = source.replace(target)

    store = MemoryStore(tmp_path / "vectors.npz", _DIM, _FP, replace_file=slow_replace)
    with (
        TestClient(
            build_app(store, _MAX_BATCH_ROWS, embedding_dim=_DIM),
            headers={"x-meiva-embedding-space": _FP},
            client=("127.0.0.1", 50000),
        ) as client,
        ThreadPoolExecutor(max_workers=8) as requests,
    ):
        assert client.post("/v1/upsert", json=_upsert_body("a.md", 0)).status_code == 200
        query = {"vector": _vec(0).tolist(), "k": 5}
        old_hits = client.post("/v1/search", json=query).json()
        old_stats = client.get("/stats").json()
        rows = [_upsert_body("a.md", 1, mtime=2), _upsert_body("b.md", 2)]
        write = requests.submit(client.post, "/v1/upsert_batch", json={"rows": rows})
        try:
            assert replacing.wait(5)
            reads = [requests.submit(client.post, "/v1/search", json=query) for _ in range(24)]
            meta = requests.submit(client.get, "/v1/meta")
            stats = requests.submit(client.get, "/stats")
            assert all(read.result(timeout=0.5).json() == old_hits for read in reads)
            assert meta.result(timeout=0.5).json() == {"a.md": [1.0, "hash-0", _FP]}
            assert stats.result(timeout=0.5).json() == old_stats
            assert not write.done()
        finally:
            release.set()
        assert write.result(timeout=5).status_code == 200
        hits = client.post("/v1/search", json=query).json()["hits"]
        assert {hit["path"] for hit in hits} == {"a.md", "b.md"}
        assert client.get("/v1/meta").json()["a.md"] == [2.0, "hash-1", _FP]
        assert client.get("/stats").json()["rows"] == 2


def test_failed_replace_leaves_live_and_persisted_snapshot_intact(tmp_path: Path) -> None:
    fail = False

    def replace_file(source: Path, target: Path) -> None:
        if fail:
            raise OSError("injected replace failure")
        _ = source.replace(target)

    store = MemoryStore(tmp_path / "vectors.npz", _DIM, _FP, replace_file=replace_file)
    with TestClient(
        build_app(store, _MAX_BATCH_ROWS, embedding_dim=_DIM),
        headers={"x-meiva-embedding-space": _FP},
        raise_server_exceptions=False,
        client=("127.0.0.1", 50000),
    ) as client:
        assert client.post("/v1/upsert", json=_upsert_body("a.md", 0)).status_code == 200
        query = {"vector": _vec(0).tolist(), "k": 5}
        old_hits = client.post("/v1/search", json=query).json()
        old_stats = client.get("/stats").json()
        old_meta = client.get("/v1/meta").json()
        fail = True
        rows = [_upsert_body("a.md", 1, mtime=2), _upsert_body("b.md", 2)]
        assert client.post("/v1/upsert_batch", json={"rows": rows}).status_code == 500
        assert not (tmp_path / "vectors.tmp.npz").exists()
        assert client.post("/v1/search", json=query).json() == old_hits
        assert client.get("/v1/meta").json() == old_meta
        assert client.get("/stats").json() == old_stats
        reopened = _store(tmp_path)
        reopened.load()
        assert reopened.all_meta() == store.all_meta()
        fail = False
        assert client.post("/v1/upsert", json=_upsert_body("c.md", 3)).status_code == 200
        assert set(client.get("/v1/meta").json()) == {"a.md", "c.md"}


def test_upsert_and_delete_reject_absolute_or_escaping_paths(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        for bad in ("/etc/passwd", "../secret.md", "notes/../a.md", "notes\\a.md", ""):
            assert client.post("/v1/upsert", json=_upsert_body(bad, 0)).status_code == 422
            assert client.post("/v1/delete", json={"path": bad}).status_code == 422


def test_cluster_token_auth_guards_v1_and_stats_but_not_healthz(tmp_path: Path) -> None:
    token = "a" * 40
    store = _store(tmp_path)
    app = build_app(store, _MAX_BATCH_ROWS, embedding_dim=_DIM, cluster_token=token)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/stats").status_code == 401
        assert client.get("/v1/meta", headers={"x-meiva-embedding-space": _FP}).status_code == 401
        assert (
            client.get("/stats", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
        )
        assert client.get("/stats", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        assert (
            client.get(
                "/v1/meta",
                headers={
                    "Authorization": f"Bearer {token}",
                    "x-meiva-embedding-space": _FP,
                },
            ).status_code
            == 200
        )


def test_write_endpoints_reject_non_loopback_clients(tmp_path: Path) -> None:
    token = "b" * 40
    store = _store(tmp_path)
    app = build_app(store, _MAX_BATCH_ROWS, embedding_dim=_DIM, cluster_token=token)
    headers = {"Authorization": f"Bearer {token}", "x-meiva-embedding-space": _FP}
    with TestClient(app, client=("10.20.30.40", 50000)) as remote:
        assert (
            remote.post("/v1/upsert", headers=headers, json=_upsert_body("a.md", 0)).status_code
            == 403
        )
        assert (
            remote.post(
                "/v1/upsert_batch", headers=headers, json={"rows": [_upsert_body("a.md", 0)]}
            ).status_code
            == 403
        )
        assert remote.post("/v1/delete", headers=headers, json={"path": "a.md"}).status_code == 403
        assert (
            remote.post(
                "/v1/delete_stale_batch",
                headers=headers,
                json={"entries": [{"path": "a.md", "kind_limits": {}}]},
            ).status_code
            == 403
        )


def test_search_text_single_hop_returns_content_hash_and_embedding_space(tmp_path: Path) -> None:
    from base.embeddings.vectors import EmbeddingAPIError

    token = "c" * 40
    ones = np.ones(_DIM, dtype=np.float32)

    class FakeEmbedder:
        async def embed_query_async(self, text: str) -> np.ndarray:
            if text == "boom":
                raise EmbeddingAPIError("backend down")
            return ones

    store = _store(tmp_path)
    store.upsert("notes/a.md", 1.0, "hash-a", ones, kind="body", chunk_idx=0)
    store.upsert("notes/b.md", 1.0, "hash-b", -ones, kind="body", chunk_idx=0)

    app = build_app(
        store,
        _MAX_BATCH_ROWS,
        embedding_dim=_DIM,
        cluster_token=token,
        query_embedder=FakeEmbedder(),
    )
    with TestClient(app, client=("10.20.30.40", 50000)) as remote:
        assert remote.post("/v1/search_text", json={"query": "hello", "k": 2}).status_code == 401
        resp = remote.post(
            "/v1/search_text",
            headers={"Authorization": f"Bearer {token}"},
            json={"query": "hello", "k": 2},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["embedding_space"] == _FP
        assert [(h["path"], h["content_hash"]) for h in body["hits"]] == [
            ("notes/a.md", "hash-a"),
            ("notes/b.md", "hash-b"),
        ]
        assert (
            remote.post(
                "/v1/search_text",
                headers={
                    "Authorization": f"Bearer {token}",
                    "x-meiva-embedding-space": "wrong-space",
                },
                json={"query": "hello", "k": 2},
            ).status_code
            == 409
        )
        assert (
            remote.post(
                "/v1/search_text",
                headers={"Authorization": f"Bearer {token}"},
                json={"query": "boom", "k": 2},
            ).status_code
            == 503
        )

    unconfigured = build_app(store, _MAX_BATCH_ROWS, embedding_dim=_DIM)
    with TestClient(unconfigured, client=("127.0.0.1", 50000)) as client:
        assert client.post("/v1/search_text", json={"query": "hello", "k": 2}).status_code == 503


def test_search_text_uses_gemini_query_embedder_and_returns_raw_cosine_scores(
    tmp_path: Path,
) -> None:
    import json

    import httpx

    from base.api_contracts.harness.model.embedding_space import GEMINI_DESCRIPTOR
    from base.embeddings.gemini import ENDPOINT, GeminiQueryEmbedder

    dim = GEMINI_DESCRIPTOR.dim
    fp = GEMINI_DESCRIPTOR.fingerprint
    doc_a = np.zeros(dim, dtype=np.float32)
    doc_a[0] = 1.0
    doc_b = np.zeros(dim, dtype=np.float32)
    doc_b[0] = 0.6
    doc_b[1] = 0.8
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        payload = json.loads(request.content.decode("utf-8"))
        text = payload["requests"][0]["content"]["parts"][0]["text"]
        if text == "zero":
            vec = [0.0] * dim
        elif text == "nan":
            return httpx.Response(200, content=b'{"embeddings":[{"values":[1e309]}]}')
        else:
            vec = doc_a.tolist()
        return httpx.Response(200, json={"embeddings": [{"values": vec}]})

    embedder = GeminiQueryEmbedder(
        timeout_s=5.0,
        api_key="fixture-gemini-key",
        transport=httpx.MockTransport(respond),
    )
    store = MemoryStore(tmp_path / "gemini.npz", dim=dim, fingerprint=fp)
    store.upsert("notes/a.md", 1.0, "hash-a", doc_a, kind="body", chunk_idx=0)
    store.upsert("notes/b.md", 1.0, "hash-b", doc_b, kind="body", chunk_idx=0)
    app = build_app(store, _MAX_BATCH_ROWS, embedding_dim=dim, query_embedder=embedder)

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.post("/v1/search_text", json={"query": "hello", "k": 2})
        assert resp.status_code == 200
        body = resp.json()
        assert body["embedding_space"] == fp
        assert [h["path"] for h in body["hits"]] == ["notes/a.md", "notes/b.md"]
        assert body["hits"][0]["score"] == pytest.approx(1.0)
        assert body["hits"][1]["score"] == pytest.approx(0.6)
        assert client.post("/v1/search_text", json={"query": "zero", "k": 2}).status_code == 503
        assert client.post("/v1/search_text", json={"query": "nan", "k": 2}).status_code == 503

    assert str(seen[0].url) == ENDPOINT
    assert seen[0].headers["x-goog-api-key"] == "fixture-gemini-key"
    req_body = json.loads(seen[0].content.decode("utf-8"))
    assert req_body["requests"][0]["taskType"] == "RETRIEVAL_QUERY"
    assert req_body["requests"][0]["outputDimensionality"] == dim


def test_stage1_pregate_and_exclusions_for_recall_vs_search(tmp_path: Path) -> None:
    from collections.abc import Sequence

    from base.api_contracts.memory_search import (
        MemoryContextBlock,
        MemorySearchPurpose,
        RerankCandidate,
        RerankHit,
    )

    dim = 4
    fp = "test:stage1:dim=4"
    query_vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    low_doc = np.array([0.55, float(np.sqrt(1.0 - 0.55**2)), 0.0, 0.0], dtype=np.float32)
    high_doc = np.array([0.85, float(np.sqrt(1.0 - 0.85**2)), 0.0, 0.0], dtype=np.float32)

    class FixedEmbedder:
        async def embed_query_async(self, text: str) -> np.ndarray:
            del text
            return query_vec

    class CountingReranker:
        def __init__(self) -> None:
            self.calls: int = 0

        async def rerank(
            self,
            query: str,
            candidates: Sequence[RerankCandidate],
            *,
            context_blocks: Sequence[MemoryContextBlock] = (),
            purpose: MemorySearchPurpose = "search",
        ) -> list[RerankHit]:
            del query, context_blocks, purpose
            self.calls += 1
            return [RerankHit(path=c.path, score=0.9, cosine=c.cosine) for c in candidates]

    store = MemoryStore(tmp_path / "stage1.npz", dim=dim, fingerprint=fp)
    store.upsert("MEMORY.md", 1.0, "h-mem", high_doc, kind="body", chunk_idx=0)
    store.upsert("sub/index.md", 1.0, "h-idx", high_doc, kind="body", chunk_idx=0)
    store.upsert("notes/seen.md", 1.0, "h-seen", high_doc, kind="body", chunk_idx=0)
    store.upsert("notes/low.md", 1.0, "h-low", low_doc, kind="body", chunk_idx=0)

    reranker = CountingReranker()
    app = build_app(
        store,
        _MAX_BATCH_ROWS,
        embedding_dim=dim,
        query_embedder=FixedEmbedder(),
        decision_reranker=reranker,
    )
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # Recall excludes MEMORY.md, index.md, and seen.md, leaving only low.md (0.55 < 0.60) -> []
        recall_resp = client.post(
            "/v1/search_text",
            json={
                "query": "deploy gateway",
                "k": 20,
                "purpose": "recall",
                "exclude": ["notes/seen.md"],
            },
        )
        assert recall_resp.status_code == 200
        assert recall_resp.json() == {"hits": [], "embedding_space": fp}
        assert reranker.calls == 0

        # Explicit search skips cosine pre-gate and still excludes navigation basenames and seen.md
        search_resp = client.post(
            "/v1/search_text",
            json={
                "query": "deploy gateway",
                "k": 20,
                "purpose": "search",
                "exclude": ["notes/seen.md"],
            },
        )
        assert search_resp.status_code == 200
        assert [h["path"] for h in search_resp.json()["hits"]] == ["notes/low.md"]
        assert search_resp.json()["hits"][0]["score"] == pytest.approx(0.55, abs=1e-4)

        # Lowering pre-gate explicitly lets recall return low.md
        recall_lower = client.post(
            "/v1/search_text",
            json={
                "query": "deploy gateway",
                "k": 20,
                "purpose": "recall",
                "exclude": ["notes/seen.md"],
                "cosine_pregate": 0.50,
            },
        )
        assert recall_lower.status_code == 200
        assert [h["path"] for h in recall_lower.json()["hits"]] == ["notes/low.md"]


def test_stage2_rerank_prompt_and_validation() -> None:
    from pydantic import ValidationError

    from base.api_contracts.memory_search import MemoryContextBlock, RerankCandidate
    from base.host.boundary.json_values import is_object_dict, is_object_list
    from meiva_meta_harness.derived.memory_search.rerank import (
        DecisionRerankError,
        build_rerank_payload,
        parse_rerank_probabilities,
    )

    with pytest.raises(ValidationError, match=r"MEMORY\.md"):
        _ = MemoryContextBlock(path="MEMORY.md", snippet="forbidden")
    with pytest.raises(ValidationError, match=r"index\.md"):
        _ = MemoryContextBlock(path="ops/index.md", snippet="forbidden")

    cands = (
        RerankCandidate(path="notes/a.md", description="Rule A", snippet="body A", cosine=0.80),
        RerankCandidate(path="notes/b.md", description="Rule B", snippet="body B", cosine=0.70),
        RerankCandidate(path="notes/c.md", description="", snippet="body C", cosine=0.90),
    )
    payload_no_ctx = build_rerank_payload("how to deploy", cands)
    input_no_ctx = payload_no_ctx["input"]
    assert is_object_list(input_no_ctx) and is_object_dict(input_no_ctx[0])
    text_no_ctx = str(input_no_ctx[0]["text"])
    assert "<already_in_context_memory>" not in text_no_ctx
    assert "<conversation_query>" in text_no_ctx
    assert "<candidate_memory_documents>" in text_no_ctx
    assert "MEMORY.md" not in text_no_ctx

    ctx = (MemoryContextBlock(path="notes/prior.md", snippet="prior rule text"),)
    payload_with_ctx = build_rerank_payload("how to deploy", cands, context_blocks=ctx)
    input_with_ctx = payload_with_ctx["input"]
    assert is_object_list(input_with_ctx) and is_object_dict(input_with_ctx[0])
    text_with_ctx = str(input_with_ctx[0]["text"])
    assert "<already_in_context_memory>" in text_with_ctx
    assert '<memory_block path="notes/prior.md">\nprior rule text\n</memory_block>' in text_with_ctx

    questions = payload_with_ctx["questions"]
    assert is_object_dict(questions)
    assert list(questions.keys()) == ["q0", "q1", "q2"]
    q0 = questions["q0"]
    assert is_object_dict(q0)
    assert q0["type"] == "noul"
    assert "<already_in_context_memory>" in str(q0["instructions"])

    with pytest.raises(DecisionRerankError, match="mismatch"):
        _ = parse_rerank_probabilities({"answers": {"q0": {"type": "noul", "noul": 0.5}}}, 2)
    with pytest.raises(DecisionRerankError, match=r"\[0, 1\]"):
        _ = parse_rerank_probabilities({"answers": {"q0": {"type": "noul", "noul": 1.2}}}, 1)


def test_stage2_rerank_endpoint_ordering_auth_and_errors(tmp_path: Path) -> None:
    import json

    import httpx

    from base.api_contracts.memory_search import MemoryContextBlock, RerankCandidate
    from meiva_meta_harness.derived.memory_search.decision_client import GeminiDecisionReranker
    from meiva_meta_harness.derived.memory_search.rerank import (
        DECISIONS_ENDPOINT,
        DECISIONS_MODEL,
    )

    cands = (
        RerankCandidate(path="notes/a.md", description="Rule A", snippet="body A", cosine=0.80),
        RerankCandidate(path="notes/b.md", description="Rule B", snippet="body B", cosine=0.70),
        RerankCandidate(path="notes/c.md", description="", snippet="body C", cosine=0.90),
    )
    ctx = (MemoryContextBlock(path="notes/prior.md", snippet="prior rule text"),)
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == DECISIONS_MODEL
        query_text = str(body["input"][0]["text"])
        if "timeout-me" in query_text:
            raise httpx.ReadTimeout("timeout", request=request)
        if "http-500" in query_text:
            return httpx.Response(500, text="server error")
        return httpx.Response(
            200,
            json={
                "answers": {
                    "q0": {"type": "noul", "noul": 0.85},
                    "q1": {"type": "noul", "noul": 0.92},
                    "q2": {"type": "noul", "noul": 0.85},
                },
                "usage": {"total_input_tokens": 321},
            },
        )

    reranker = GeminiDecisionReranker(
        api_key="decision-fixture-key",
        timeout_s=5.0,
        transport=httpx.MockTransport(respond),
    )
    token = "d" * 40
    app = build_app(
        _store(tmp_path),
        _MAX_BATCH_ROWS,
        embedding_dim=_DIM,
        cluster_token=token,
        decision_reranker=reranker,
    )
    req_json = {
        "query": "how to deploy",
        "purpose": "recall",
        "candidates": [c.model_dump() for c in cands],
        "context_blocks": [b.model_dump() for b in ctx],
    }
    with TestClient(app, client=("10.20.30.40", 50000)) as remote:
        assert remote.post("/v1/rerank", json=req_json).status_code == 401
        ok = remote.post("/v1/rerank", headers={"Authorization": f"Bearer {token}"}, json=req_json)
        assert ok.status_code == 200
        # b (0.92), then tie 0.85 broken by cosine desc: c (0.90) before a (0.80)
        assert ok.json() == {
            "hits": [
                {"path": "notes/b.md", "score": 0.92, "cosine": 0.70},
                {"path": "notes/c.md", "score": 0.85, "cosine": 0.90},
                {"path": "notes/a.md", "score": 0.85, "cosine": 0.80},
            ]
        }
        assert (
            remote.post(
                "/v1/rerank",
                headers={"Authorization": f"Bearer {token}"},
                json={**req_json, "extra_field": True},
            ).status_code
            == 422
        )
        assert (
            remote.post(
                "/v1/rerank",
                headers={"Authorization": f"Bearer {token}"},
                json={**req_json, "query": "timeout-me"},
            ).status_code
            == 503
        )
        assert (
            remote.post(
                "/v1/rerank",
                headers={"Authorization": f"Bearer {token}"},
                json={**req_json, "query": "http-500"},
            ).status_code
            == 503
        )

    assert str(seen[0].url) == DECISIONS_ENDPOINT
    assert seen[0].headers["x-goog-api-key"] == "decision-fixture-key"

    unconfigured = build_app(_store(tmp_path / "u"), _MAX_BATCH_ROWS, embedding_dim=_DIM)
    with TestClient(unconfigured, client=("127.0.0.1", 50000)) as client:
        assert client.post("/v1/rerank", json=req_json).status_code == 503
