#!/usr/bin/env python
"""Vendored-runtime pgvector smoke — the CI hard gate (CTO acceptance red line).

Proves on the real pinned artifacts that the vendored relocatable Postgres PLUS
the injected pgvector extension files work end to end, with no host Postgres:
download the pinned zonky PG (ensure_pg_binaries) -> inject the pinned pgvector
files (ensure_pgvector) -> start a throwaway cluster on the vendored binaries ->
CREATE EXTENSION vector + distance queries -> NOSUPERUSER semantics (the
extension is listed to a NOSUPERUSER role, and once `meiva start`'s superuser
connection has pre-created it, that role's CREATE EXTENSION IF NOT EXISTS is a
harmless no-op, not a privilege error — verified empirically on a real
injected tree).

Runs as the dedicated CI job `backend-pgvector-smoke` on Linux x86_64 (the
acceptance evidence for the PGDG deb leg) and locally on supported hosts
(macOS = Homebrew bottle leg). Deliberately a script, not a pytest test: the
test suite's session fixture provisions its own Postgres via pg_tool, so a
vendored-only CI job cannot run pytest at all.

Exit 0 = the injected tree served CREATE EXTENSION + queries; anything else
fails the job.
"""

from __future__ import annotations

import platform
import sys
from dataclasses import dataclass
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import class_row

from base.clock import SYSTEM_TIMERS
from base.cluster.dataplane import runtime_binaries as rb
from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig, configured_base
from base.cluster.dataplane.pg_tools import throwaway_postgres
from base.config import ConfigBoot
from base.paths import meiva_home


@dataclass(frozen=True)
class _Distance:
    distance: float


@dataclass(frozen=True)
class _Count:
    available: int


def _assert_platform_supported(system: str, machine: str) -> None:
    supported = (system == "Darwin" and machine == "arm64") or (
        system == "Linux" and machine in ("x86_64", "amd64")
    )
    if not supported:
        raise RuntimeError(
            f"no pinned pgvector artifact for {system}/{machine} (linux/arm64 and darwin/x86_64 are out of matrix)"
        )


def main() -> int:
    system, machine = platform.system(), platform.machine()
    _assert_platform_supported(system, machine)
    home = meiva_home()
    bin_dir = rb.ensure_pg_binaries(home=home, system=system, machine=machine)
    rb.ensure_pgvector(home=home, system=system, machine=machine)

    pg_dir = rb.vendored_pg_dir(home)
    injected_sql = next((pg_dir / "share/postgresql/extension").glob("vector--*.sql"), None)
    if injected_sql is None:
        raise RuntimeError(f"pgvector injection incomplete at {pg_dir}/share/postgresql/extension")
    if rb.vendored_pg_bin_dir(home) != bin_dir:
        raise RuntimeError(f"vendored bin dir resolution drifted: {rb.vendored_pg_bin_dir(home)}")

    # The throwaway cluster resolves initdb/pg_ctl via pg_tool, which prefers
    # the vendored tree just built — so everything below runs on the vendored
    # binaries, not any host install.
    config = ConfigBoot()
    config.read_process_environment()
    throwaway = ThrowawayConfig(
        configured_base(config.view.data_plane.pg_throwaway_base),
        home=home,
        environ=config.process_environment(),
        timers=SYSTEM_TIMERS,
    )
    with throwaway_postgres(config=throwaway) as url:
        port = urlsplit(url).port
        with psycopg.connect(url) as conn:
            conn.execute("CREATE EXTENSION vector")
            conn.execute("CREATE TABLE smoke_vectors (v vector(3))")
            conn.execute("INSERT INTO smoke_vectors (v) VALUES ('[1,2,3]'), ('[4,5,6]')")
            with conn.cursor(row_factory=class_row(_Distance)) as cursor:
                rows = cursor.execute(
                    "SELECT v <-> '[1,2,4]'::vector AS distance FROM smoke_vectors ORDER BY 1"
                ).fetchall()
                if len(rows) != 2:
                    raise RuntimeError(f"L2 query returned {len(rows)} rows, expected 2")
                # L2: [1,2,3] vs [1,2,4] = 1.0; [4,5,6] vs [1,2,4] = sqrt(9+9+4).
                if abs(rows[0].distance - 1.0) >= 1e-6:
                    raise RuntimeError(f"L2 distance mismatch on row 1: {rows[0]}")
                if abs(rows[1].distance - (9 + 9 + 4) ** 0.5) >= 1e-6:
                    raise RuntimeError(f"L2 distance mismatch on row 2: {rows[1]}")
                cosine = cursor.execute(
                    "SELECT '[1,0,0]'::vector <=> '[1,0,0]'::vector AS distance"
                ).fetchone()
                if cosine is None or abs(cosine.distance) >= 1e-6:
                    raise RuntimeError(f"cosine distance mismatch: {cosine}")
            # NOSUPERUSER semantics the runtime relies on (see module docstring).
            conn.execute("CREATE ROLE smoke_nosuper LOGIN NOSUPERUSER")
        with psycopg.connect(f"postgresql://smoke_nosuper@127.0.0.1:{port}/meiva_citest") as conn:
            with conn.cursor(row_factory=class_row(_Count)) as cursor:
                row = cursor.execute(
                    "SELECT count(*)::int AS available FROM pg_available_extensions WHERE name = 'vector'"
                ).fetchone()
            if row is None or row.available != 1:
                raise RuntimeError(
                    "pg_available_extensions does not list 'vector' for a NOSUPERUSER role"
                )
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")

    return 0


if __name__ == "__main__":
    sys.exit(main())
