#!/usr/bin/env python
"""Run scripts/ci/test_migrations_apply.sh against a throwaway native Postgres.

The migration smoke applies baseline-pending migrations in order + exercises
trigger paths on a fresh DB (catches migration bodies referencing wrong columns
— see the script's header). It needs a real Postgres server; this wrapper starts
an ephemeral native cluster (no Docker) via the shared `throwaway_postgres`
helper.
"""

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import psycopg

from base.clock import SYSTEM_TIMERS
from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig, configured_base
from base.cluster.dataplane.pg_tools import throwaway_postgres
from base.config import ConfigBoot
from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import FORWARD_MIGRATIONS, forward_by_name
from base.deploy.schema.migration_layout import MIGRATIONS_DIR, list_migration_files
from base.deploy.schema.migrations import (
    applied_migration_names,
    apply_pending_migrations,
    check_schema_version,
)
from base.paths import meiva_home

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _schema_phase(phase: Literal["compatible", "expanded"], dbname: str) -> int:
    if not re.fullmatch(r"meiva_migration_full_[0-9]+", dbname):
        raise ValueError("Expected a disposable convergence database")
    markers = forward_by_name(FORWARD_MIGRATIONS)
    with psycopg.connect("", dbname=dbname, autocommit=True) as conn:
        if conn.execute("SELECT EXISTS (SELECT 1 FROM machine_units)").fetchone() != (False,):
            raise RuntimeError("Smoke phases require an unregistered convergence database")
        if phase == "compatible":
            before = applied_migration_names(conn)
            _ = apply_pending_migrations(
                conn, machine_name=lambda: "smoke", migrations_dir=MIGRATIONS_DIR, home=_REPO_ROOT
            )
            if applied_migration_names(conn).intersection(markers) != before.intersection(markers):
                raise RuntimeError("Ordinary startup changed the set of applied forward markers")
        else:
            _expand(conn)
        check_schema_version(conn, migrations_dir=MIGRATIONS_DIR)
    print(f"ok {phase} schema admits startup")
    return 0


def _expand(conn: psycopg.Connection) -> None:
    files = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))
    applied = applied_migration_names(conn)
    pending = {m.name: m for m in FORWARD_MIGRATIONS if m.name not in applied}
    while pending:
        marker = next((m for m in pending.values() if m.dependencies <= applied), None)
        if marker is None:
            raise RuntimeError(
                f"Missing dependencies for pending forward markers: {sorted(pending)}"
            )
        apply_forward_sql(conn, marker, files[marker.name])
        if marker.name not in applied_migration_names(conn):
            raise RuntimeError(f"Explicit forward apply did not record {marker.name}")
        print(f"ok explicitly applied {marker.name}")
        applied.add(marker.name)
        del pending[marker.name]


def main(python: str) -> int:
    config = ConfigBoot()
    config.read_process_environment()
    throwaway = ThrowawayConfig(
        configured_base(config.view.data_plane.pg_throwaway_base),
        home=meiva_home(),
        environ=os.environ,
        timers=SYSTEM_TIMERS,
    )
    with throwaway_postgres(config=throwaway) as url:
        u = urlparse(url)
        if not (u.hostname and u.port and u.username):
            raise RuntimeError(f"malformed cluster url: {url}")
        env = {
            **os.environ,
            "PGHOST": u.hostname,
            "PGPORT": str(u.port),
            "PGUSER": u.username,
            "PGPASSWORD": u.password or "",
            "PGDATABASE": u.path.lstrip("/"),
            "MEIVA_MIGRATION_SMOKE_PYTHON": python,
        }
        proc = subprocess.run(
            ["bash", "scripts/ci/test_migrations_apply.sh"], cwd=_REPO_ROOT, env=env, check=False
        )
        return proc.returncode


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--compatible":
        sys.exit(_schema_phase("compatible", args[1]))
    if len(args) == 2 and args[0] == "--expanded":
        sys.exit(_schema_phase("expanded", args[1]))
    if args:
        sys.exit("usage: migration_smoke.py [--compatible DB | --expanded DB]")
    sys.exit(main(sys.executable))
