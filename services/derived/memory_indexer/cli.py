# meiva:note
# Explicit CLI launch of the memory-indexer daemon: the embedding provider, the search service
# address, the memory directory and the health port all come from flags, with defaults derived
# from `--home`, so a managed host sidecar starts it with no configuration owner and no remote
# configuration fetch. Secrets are never flags: the API keys come from the environment mapping
# the caller passes in.

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from base.daemon.endpoints import ServiceEndpoint
from base.host.env.port_table import FIXED_PORTS
from base.paths import memory_dir
from services.derived.memory_indexer.config import MemoryIndexerInputs
from services.derived.memory_indexer.embeddings import factory

DEFAULT_SEARCH_URI = "http://127.0.0.1:19531"
DEFAULT_EMBED_TIMEOUT_S = 60.0
_GEMINI_KEY_ENV = "GEMINI_API_KEY"
_GEMMA_KEY_ENV = "MEIVA_EMBEDDINGGEMMA_API_KEY"


@dataclass(frozen=True)
class ExplicitLaunch:
    home: Path
    memory_dir: Path
    endpoint: ServiceEndpoint
    inputs: MemoryIndexerInputs


def _key(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name, "").strip()
    return value or None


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


def parse_explicit_launch(
    argv: Sequence[str], *, default_home: Path, environ: Mapping[str, str]
) -> ExplicitLaunch:
    parser = argparse.ArgumentParser(description="Memory indexer (explicit launch)")
    _ = parser.add_argument("--home", type=Path, default=default_home)
    _ = parser.add_argument("--memory-dir", type=Path, default=None)
    _ = parser.add_argument("--pidfile", type=Path, default=None)
    _ = parser.add_argument("--health-port", type=int, default=FIXED_PORTS["memory_indexer"])
    _ = parser.add_argument("--search-uri", default=DEFAULT_SEARCH_URI)
    _ = parser.add_argument("--search-backend", default="numpy")
    _ = parser.add_argument("--embedding-backend", default="gemini")
    _ = parser.add_argument("--embedding-url", default=None, help="the /v1/embeddings endpoint")
    _ = parser.add_argument("--embedding-model", default=None)
    _ = parser.add_argument("--embedding-revision", default=None)
    _ = parser.add_argument("--embed-timeout", type=float, default=DEFAULT_EMBED_TIMEOUT_S)
    ns = parser.parse_args(argv, namespace=_Args())
    home = ns.home.expanduser().resolve()
    health_port = ns.health_port
    if not 0 < health_port < 65536:
        parser.error("--health-port must be in 1..65535")
    if ns.embed_timeout <= 0:
        parser.error("--embed-timeout must be positive")
    name = ns.embedding_backend
    gemma_key = _key(environ, _GEMMA_KEY_ENV)
    try:
        gemma_config = factory.embeddinggemma_config(
            name,
            endpoint=ns.embedding_url,
            model=ns.embedding_model,
            revision=ns.embedding_revision,
            api_key=gemma_key,
        )
    except ValueError as exc:
        parser.error(str(exc))
    pidfile, memory = ns.pidfile, ns.memory_dir
    return ExplicitLaunch(
        home=home,
        memory_dir=(memory or memory_dir(home=home)).expanduser().resolve(),
        endpoint=ServiceEndpoint(
            "memory_indexer",
            health_port,
            (pidfile or home / "run" / "memory_indexer.pid").expanduser(),
        ),
        inputs=MemoryIndexerInputs(
            embedding_name=name,
            embed_timeout_s=ns.embed_timeout,
            api_key=_key(environ, _GEMINI_KEY_ENV),
            backend_name=ns.search_backend,
            search_uri=ns.search_uri,
            embeddinggemma_config=gemma_config,
        ),
    )
