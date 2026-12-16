"""Startup preflight probes — one per backend, one dispatcher (CTO ruling
2026-08-30, direction ②).

The indexer daemon runs the selected backend's probe BEFORE the connect
retry loop. Two outcomes matter:

- `fatal=True` — the backend can never work, no matter how long we retry
  (e.g. the cluster Postgres lacks the pgvector extension binaries). The
  daemon exits immediately with an actionable message instead of a 30s
  retry storm followed by an opaque crash and a 503 search surface.
- `fatal=False` — the backend is not reachable right now, but might be
  booting (`meiva start` spawns the storage services just before the
  indexer). The message is logged as a warning and appended to the retry
  loop's terminal error, so the operator still gets the actionable fix
  ("what is missing / how to fix / which backend to switch to") when the
  retries exhaust.

Probes traverse what they certify: a real GET
/meta for the numpy service, a read-only `pg_available_extensions` check
for pgvector — not a bare TCP connect
(`docs/conventions/defensive-patterns.md`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from base.db import Database
from services.derived.memory_indexer.backends.base import EMBEDDING_SPACE_HEADER, INDEX_API_PREFIX

_PROBE_TIMEOUT_S = 3.0


@dataclass(frozen=True)
class ProbeResult:
    """`message` is the human-actionable failure explanation (None = healthy);
    `fatal` says retrying cannot fix it."""

    message: str | None
    fatal: bool = False


def _probe_numpy(database: Database, uri: str, fingerprint: str | None) -> ProbeResult:
    """The memory_search service must answer a real GET /meta at the
    configured URI. Not reachable = transient (the session may still be
    booting) — same retry semantics as the Postgres probe."""
    del database  # the uniform probe signature; this backend has no database
    if fingerprint is None:
        raise ValueError("numpy preflight requires the configured embedding fingerprint")
    try:
        resp = httpx.get(
            f"{uri}{INDEX_API_PREFIX}/meta",
            headers={EMBEDDING_SPACE_HEADER: fingerprint},
            timeout=_PROBE_TIMEOUT_S,
        )
        resp.raise_for_status()
        return ProbeResult(message=None)
    except Exception as exc:
        return ProbeResult(
            message=(
                f"memory_search service is not reachable at {uri} "
                f"({type(exc).__name__}: {exc}) — the memory-search session may "
                "still be booting (`meiva start` spawns it before the indexer); if "
                "it stays down, ensure the session is not disabled, or set "
                "MEIVA_MEMORY_SEARCH_BACKEND=numpy (default)"
            )
        )


PROBES: dict[str, Callable[[Database, str, str | None], ProbeResult]] = {
    "numpy": _probe_numpy,
}


def probe_backend(
    name: str, database: Database, *, uri: str, fingerprint: str | None = None
) -> ProbeResult:
    """The preflight verdict for backend `name`.

    Unknown names are a fatal verdict too (with the fix): an unrecognized
    `MEIVA_MEMORY_SEARCH_BACKEND` must not silently fall back to numpy."""
    probe = PROBES.get(name)
    if probe is None:
        known = ", ".join(sorted(PROBES))
        return ProbeResult(
            message=(
                f"unknown memory search backend {name!r} (known: {known}) — "
                f"set MEIVA_MEMORY_SEARCH_BACKEND to one of: {known}"
            ),
            fatal=True,
        )
    return probe(database, uri, fingerprint)
