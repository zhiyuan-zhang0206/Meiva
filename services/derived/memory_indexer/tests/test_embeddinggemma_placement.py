from __future__ import annotations

import pytest

from base.api_contracts.harness.model.embedding_space import get_descriptor
from services.derived.embeddinggemma import client as embeddinggemma
from services.derived.embeddinggemma.contract import DEFAULT_MODEL
from services.derived.memory_indexer.embeddings import factory

REVISION = "e7a8a2204b91e0f96e92960e84a09a89212e1633dcb7575a9bf3378b4df77f4c"
HOST = "10.64.0.7"
OTHER = "10.64.0.9"


def _indexer(
    *,
    endpoint: str | None = None,
    model: str | None = None,
    revision: str = REVISION,
    host: str = "",
    port: int = 9379,
    self_host: str = "",
) -> embeddinggemma.EmbeddingGemmaConfig:
    config = factory.embeddinggemma_config(
        "embeddinggemma",
        endpoint=endpoint,
        model=model,
        revision=revision,
        api_key=None,
        placement_host=host,
        placement_port=port,
        self_host=self_host,
    )
    assert config is not None
    return config


def _fingerprint(config: embeddinggemma.EmbeddingGemmaConfig) -> str:
    return embeddinggemma.EmbeddingGemmaProvider(config, timeout_s=1).fingerprint


def test_the_indexer_derives_the_endpoint_and_default_model_from_the_placement() -> None:
    config = _indexer(host=HOST, port=9400, self_host=OTHER)
    assert config.endpoint == f"http://{HOST}:9400/v1/embeddings"
    assert config.model == DEFAULT_MODEL
    assert config.revision == REVISION


def test_the_hosting_machine_dials_loopback() -> None:
    config = _indexer(host=HOST, self_host=HOST)
    assert config.endpoint == "http://127.0.0.1:9379/v1/embeddings"


def test_explicit_endpoint_and_model_override_the_placement() -> None:
    config = _indexer(
        host=HOST,
        self_host=OTHER,
        endpoint="http://external.example:8080/v1/embeddings",
        model="/legacy/model.litertlm,gpu",
    )
    assert config.endpoint == "http://external.example:8080/v1/embeddings"
    assert config.model == "/legacy/model.litertlm,gpu"


def test_an_unmanaged_deployment_is_unchanged_and_still_needs_both_values() -> None:
    config = _indexer(
        endpoint="http://127.0.0.1:9379/v1/embeddings",
        model="/home/user/litert-probe/model.litertlm,cpu",
    )
    assert config.endpoint == "http://127.0.0.1:9379/v1/embeddings"
    assert config.model == "/home/user/litert-probe/model.litertlm,cpu"
    with pytest.raises(ValueError, match="requires its endpoint"):
        _indexer(endpoint="http://127.0.0.1:9379/v1/embeddings")


def test_the_space_fingerprint_survives_every_device_and_placement_change() -> None:
    legacy_cpu = _indexer(
        endpoint="http://127.0.0.1:9379/v1/embeddings",
        model="/home/user/litert-probe/model.litertlm,cpu",
    )
    legacy_gpu = _indexer(
        endpoint="http://127.0.0.1:9379/v1/embeddings",
        model="/home/user/litert-probe/model.litertlm,gpu",
    )
    managed = _indexer(host=HOST, self_host=HOST)
    moved = _indexer(host=OTHER, port=9500, self_host=HOST)
    expected = get_descriptor("embeddinggemma", revision=REVISION).fingerprint
    for config in (legacy_cpu, legacy_gpu, managed, moved):
        assert _fingerprint(config) == expected


def test_a_different_revision_is_the_only_thing_that_changes_the_space() -> None:
    first = _fingerprint(_indexer(host=HOST))
    other = _indexer(host=HOST, revision="a" * 64)
    assert _fingerprint(other) != first
