"""Throwaway Postgres + Redis for the test / eval suites — native processes, no Docker.

Each pytest-session worker gets its OWN throwaway Postgres cluster and Redis
server: the Postgres cluster comes from `base.cluster.dataplane.pg_tools.throwaway_postgres`
(a fresh `initdb` on an ephemeral localhost port), and a `redis-server` runs on
its own ephemeral port. The provisioning fixtures point `settings.data_plane.db_url` /
`settings.data_plane.redis_url` at them. No external server and no `*_DB_URL` env var is
needed — the fixture *owns* the server, torn down on context exit.

One server process per worker = the same isolation the old per-worker container
gave, minus the Docker dependency: nothing to pull, no daemon, no socket mount,
no sibling-container engine contention. Postgres is started (not mocked) because
Meiva's durable inbound queue (the claim node's SELECT + recheck) and history
persistence (the LangGraph `PostgresSaver`) both live in it; neither has a
faithful in-process fake.

Both servers run with durability off and their data dir on tmpfs when available
(`/dev/shm` on Linux) — the data is disposable, so durability is pointless and
RAM-backing takes contended host disk I/O off the path (the disk stall that was
the e2e lifecycle flake).
"""

import random
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from pathlib import Path

import psycopg
import redis

from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig
from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.host.env import port_lease
from base.native_process.os_platform import Platform
from base.paths.home import resolve_meiva_home

_SCHEMA_SQL = Path(__file__).resolve().parents[3] / "db" / "schema.sql"

_TMPFS_BASE = "/dev/shm" if Path("/dev/shm").is_dir() else None  # noqa: S108 — deliberate tmpfs for throwaway server data


def native_test_system() -> str:
    # meiva:note
    # host-ok: base/cluster/postgres.py read_receipt verifies that a real postmaster's receipt names this host.
    return Platform.current().system


# meiva:note
# One port this session holds, from the host-wide lease.
#
# This used to probe `:0` and close, accepting the release-to-bind window as "the
# server's own bind latency": a parallel xdist worker could be handed the same
# number before the server bound it, and the collision surfaced as the spawned
# server dying (then `wait_port` times out). The lease refuses the number to every
# other live holder on the host, so that window no longer decides the outcome.
def free_port() -> int:
    return port_lease.lease_ports(1, rng=random.SystemRandom())[0]


def wait_port(port: int, timeout: float = 30.0, host: str = "127.0.0.1") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
            if s.connect_ex((host, port)) == 0:
                return
        time.sleep(0.05)
    raise RuntimeError(f"server on {host}:{port} did not become ready in {timeout}s")


@contextmanager
def postgres(
    *, config: ThrowawayConfig, machine_name: Callable[[], str], watch_stalls: bool = True
) -> Generator[str]:
    """A throwaway Postgres cluster with db/schema.sql + checkpoint tables + all
    pending migrations applied, ready for the test suite. Yields a psycopg
    connection URL.

    schema.sql stamps only the baseline sentinel; a real `meiva start` then applies
    every post-baseline migration during bring-up. Mirror that here so the test
    DB's applied-set matches the code's required-set — otherwise a daemon that
    verifies the schema at startup (`assert_schema_current`, e.g. the e2e ops
    server) aborts against a DB left behind the first real post-baseline
    migration, and its port never binds. Applying migrations at provisioning time
    keeps every future migration covered without special-casing any one of them.
    """
    from base.cluster.dataplane.pg_tools import throwaway_postgres
    from base.deploy.schema.migrations import apply_pending_migrations

    with throwaway_postgres(
        schema_sql=_SCHEMA_SQL.read_text(), watch_stalls=watch_stalls, config=config
    ) as url:
        # Non-autocommit conn: apply_pending_migrations manages its own
        # per-migration transactions + advisory lock.
        with psycopg.connect(url) as conn:
            apply_pending_migrations(
                conn,
                machine_name=machine_name,
                migrations_dir=MIGRATIONS_DIR,
                home=resolve_meiva_home(),
            )
        yield url


@contextmanager
def redis_server() -> Generator[str]:
    """Start a throwaway redis-server on an ephemeral port, yield its URL.
    The process + data dir are destroyed on context exit."""
    tmp = Path(tempfile.mkdtemp(prefix="meiva-redis-", dir=_TMPFS_BASE))
    port = free_port()
    proc = subprocess.Popen(  # noqa: S603 — argv is the static redis-server path + flags
        [
            "redis-server",
            "--port",
            str(port),
            "--bind",
            "127.0.0.1",
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            str(tmp),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_port(port)
        url = f"redis://127.0.0.1:{port}/0"
        with redis.Redis.from_url(url) as r:  # pyright: ignore[reportUnknownMemberType]
            r.ping()  # pyright: ignore[reportUnknownMemberType]
            # A subprocess (e2e gateway / ops daemon) loads Settings fresh, which
            # re-derives the redis_url username to the test suite's cluster ACL user
            # `meiva_citest` (the suite's URL-carried identity, tests/fixtures/env_bootstrap.py). This throwaway
            # redis has only the `default` user, so add `meiva_citest` as a nopass
            # full-access user (the redis analog of the throwaway pg's peer-superuser
            # `meiva_citest`) — otherwise that connection is rejected (WRONGPASS / no
            # such user).
            r.execute_command(  # pyright: ignore[reportUnknownMemberType]
                "ACL",
                "SETUSER",
                "meiva_citest",
                "on",
                "nopass",
                "~*",
                # Prod-shaped channel grants (mirrors ensure_cluster_redis_acl):
                # the wildcard `&*` masked the hosted dispatcher's need for the
                # `&meiva:inbound:*` subscription-pattern grant (soak startup bug
                # 2026-08-30) — every redis consumer in this suite must live
                # under the production channel scope.
                "&meiva:*",
                "&meiva:inbound:*",
                "+@all",
            )
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # A wedged redis-server must not leak (and must not mask the
            # test's original exception): kill it.
            proc.kill()
            proc.wait(timeout=10)
        shutil.rmtree(tmp, ignore_errors=True)
