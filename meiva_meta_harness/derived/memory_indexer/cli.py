# meiva:note
# Explicit CLI launch of the memory-indexer daemon: the search service address,
# the memory directory, the embed timeout and the health port all come from flags,
# with defaults derived from `--meiva-home`, so a managed host sidecar starts it
# with no configuration owner and no remote configuration fetch. `GEMINI_API_KEY`
# is never a flag: the sidecar takes `--credentials-file` (the host.json-named
# host credentials file) and reads it with the shared strict reader;
# `--require-api-key` fails the start when `GEMINI_API_KEY` is missing.

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.daemon.endpoints import ServiceEndpoint
from base.host.env.port_table import DEFAULT_MEMORY_SEARCH_URI, FIXED_PORTS
from base.host.net.auth import read_token_file
from base.paths import memory_dir
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials, read_credentials_file

DEFAULT_EMBED_TIMEOUT_S = 60.0
_GEMINI_KEY_ENV = "GEMINI_API_KEY"


# meiva:note
# What the indexer daemon takes from its launch flags and credentials file, read once by its root:
# the embedding call budget, Gemini API key and search service address. All of it is restart-bound.
@dataclass(frozen=True)
class MemoryIndexerInputs:
    embed_timeout_s: float
    api_key: str | None = field(repr=False)
    search_uri: str
    cluster_token: str | None = field(default=None, repr=False)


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
    embed_timeout: float
    credentials_file: Path | None
    require_api_key: bool
    token_file: Path | None


def parse_explicit_launch(argv: Sequence[str], *, default_home: Path, uid: int) -> ExplicitLaunch:
    parser = argparse.ArgumentParser(description="Memory indexer (explicit launch)")
    _ = parser.add_argument("--meiva-home", dest="home", type=Path, default=default_home)
    _ = parser.add_argument("--memory-dir", type=Path, default=None)
    _ = parser.add_argument("--pidfile", type=Path, default=None)
    _ = parser.add_argument("--health-port", type=int, default=FIXED_PORTS["memory_indexer"])
    _ = parser.add_argument("--search-uri", default=DEFAULT_MEMORY_SEARCH_URI)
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
        help="fail the start when GEMINI_API_KEY has no value",
    )
    _ = parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="private bearer token file (meiva.token, mode 0600, host user owned)",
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
    gemini_key = _key(credentials, _GEMINI_KEY_ENV)
    if ns.require_api_key and gemini_key is None:
        parser.error(
            f"--require-api-key needs {_GEMINI_KEY_ENV} in the host credentials file named by "
            "--credentials-file"
        )
    cluster_token: str | None = None
    if ns.token_file is not None:
        try:
            cluster_token = read_token_file(ns.token_file, uid=uid)
        except ValueError as exc:
            parser.error(str(exc))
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
            embed_timeout_s=ns.embed_timeout,
            api_key=gemini_key,
            search_uri=ns.search_uri,
            cluster_token=cluster_token,
        ),
    )
