# meiva:note
# Explicit CLI launch of the memory-indexer daemon: the embedding provider, the search service
# address, the memory directory and the health port all come from flags, with defaults derived
# from `--meiva-home`, so a managed host sidecar starts it with no configuration owner and no remote
# configuration fetch. The API keys are never flags: the sidecar takes `--credentials-file` (the
# host.json-named host credentials file) and reads `GEMINI_API_KEY` and
# `MEIVA_EMBEDDINGGEMMA_API_KEY` from it with the shared strict reader; `--require-api-key` fails
# the start when the selected embedding backend's key is missing.

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.api_contracts.embeddinggemma import DEFAULT_PORT
from base.daemon.endpoints import ServiceEndpoint
from base.embeddings import client as embeddinggemma
from base.embeddings.client import EmbeddingGemmaConfig
from base.embeddings.placement import client_target
from base.host.env.port_table import DEFAULT_MEMORY_SEARCH_URI, FIXED_PORTS
from base.paths import memory_dir
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials, read_credentials_file

GEMINI = "gemini"

DEFAULT_EMBED_TIMEOUT_S = 60.0
_GEMINI_KEY_ENV = "GEMINI_API_KEY"
_GEMMA_KEY_ENV = "MEIVA_EMBEDDINGGEMMA_API_KEY"


# meiva:note
# What the indexer daemon takes from its launch flags and credentials file, read once by its root:
# the embedding provider and its call budget, the storage backend and the address of the search
# service. All of it is restart-bound.
@dataclass(frozen=True)
class MemoryIndexerInputs:
    embedding_name: str
    embed_timeout_s: float
    api_key: str | None = field(repr=False)
    backend_name: str
    search_uri: str
    embeddinggemma_config: EmbeddingGemmaConfig | None = None


@dataclass(frozen=True)
class ExplicitLaunch:
    home: Path
    memory_dir: Path
    endpoint: ServiceEndpoint
    inputs: MemoryIndexerInputs


def _key(credentials: HostCredentials, name: str) -> str | None:
    value = credentials.get(name)
    return value.strip() if value and value.strip() else None


class _Args(argparse.Namespace):
    home: Path
    memory_dir: Path | None
    pidfile: Path | None
    health_port: int
    search_uri: str
    search_backend: str
    embedding_backend: str
    embedding_url: str | None
    embedding_model: str | None
    embedding_revision: str | None
    embed_timeout: float
    credentials_file: Path | None
    require_api_key: bool


def parse_explicit_launch(argv: Sequence[str], *, default_home: Path, uid: int) -> ExplicitLaunch:
    parser = argparse.ArgumentParser(description="Memory indexer (explicit launch)")
    _ = parser.add_argument("--meiva-home", dest="home", type=Path, default=default_home)
    _ = parser.add_argument("--memory-dir", type=Path, default=None)
    _ = parser.add_argument("--pidfile", type=Path, default=None)
    _ = parser.add_argument("--health-port", type=int, default=FIXED_PORTS["memory_indexer"])
    _ = parser.add_argument("--search-uri", default=DEFAULT_MEMORY_SEARCH_URI)
    _ = parser.add_argument("--search-backend", default="numpy")
    _ = parser.add_argument("--embedding-backend", default=GEMINI)
    _ = parser.add_argument("--embedding-url", default=None, help="the /v1/embeddings endpoint")
    _ = parser.add_argument("--embedding-model", default=None)
    _ = parser.add_argument("--embedding-revision", default=None)
    _ = parser.add_argument("--embed-timeout", type=float, default=DEFAULT_EMBED_TIMEOUT_S)
    _ = parser.add_argument(
        "--credentials-file",
        type=Path,
        default=None,
        help="host credentials file named by host.json (mode 0600, host user owned)",
    )
    _ = parser.add_argument(
        "--require-api-key",
        action="store_true",
        help="fail the start when the selected embedding backend's key has no value",
    )
    ns = parser.parse_args(argv, namespace=_Args())
    home = ns.home.resolve()
    health_port = ns.health_port
    if not 0 < health_port < 65536:
        parser.error("--health-port must be in 1..65535")
    if ns.embed_timeout <= 0:
        parser.error("--embed-timeout must be positive")
    credentials = NO_CREDENTIALS
    if ns.credentials_file is not None:
        try:
            credentials = read_credentials_file(ns.credentials_file, uid=uid)
        except ValueError as exc:
            parser.error(str(exc))
    name = ns.embedding_backend
    gemini_key = _key(credentials, _GEMINI_KEY_ENV)
    gemma_key = _key(credentials, _GEMMA_KEY_ENV)
    try:
        gemma_config = embeddinggemma_config(
            name,
            endpoint=ns.embedding_url,
            model=ns.embedding_model,
            revision=ns.embedding_revision,
            api_key=gemma_key,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if ns.require_api_key:
        key_env, key = (
            (_GEMMA_KEY_ENV, gemma_key)
            if name == embeddinggemma.NAME
            else (_GEMINI_KEY_ENV, gemini_key)
        )
        if key is None:
            parser.error(
                f"--require-api-key needs {key_env} in the host credentials file named by "
                "--credentials-file"
            )
    pidfile, memory = ns.pidfile, ns.memory_dir
    return ExplicitLaunch(
        home=home,
        memory_dir=(memory or memory_dir(home=home)).resolve(),
        endpoint=ServiceEndpoint(
            "memory_indexer",
            health_port,
            (pidfile or home / "run" / "memory_indexer.pid"),
        ),
        inputs=MemoryIndexerInputs(
            embedding_name=name,
            embed_timeout_s=ns.embed_timeout,
            api_key=gemini_key,
            backend_name=ns.search_backend,
            search_uri=ns.search_uri,
            embeddinggemma_config=gemma_config,
        ),
    )


def embeddinggemma_config(
    name: str,
    *,
    endpoint: str | None,
    model: str | None,
    revision: str | None,
    api_key: str | None,
    placement_host: str = "",
    placement_port: int = DEFAULT_PORT,
    self_host: str = "",
) -> embeddinggemma.EmbeddingGemmaConfig | None:
    # meiva:note
    # Validate the selected backend's raw configuration without touching the network. The
    # launch-spec values supply the endpoint, model locator and revision; an explicit value
    # always wins.
    if name != embeddinggemma.NAME:
        return None
    endpoint, model = client_target(
        endpoint=endpoint,
        model=model,
        host=placement_host,
        port=placement_port,
        self_host=self_host,
    )
    if endpoint is None or model is None or revision is None:
        raise ValueError(
            "embeddinggemma requires its endpoint, model locator and revision from the launch "
            "spec: --embedding-url, --embedding-model and --embedding-revision on the "
            "memory-indexer sidecar (from host.json deploy.embedding)"
        )
    return embeddinggemma.EmbeddingGemmaConfig(endpoint, model, revision, api_key)
