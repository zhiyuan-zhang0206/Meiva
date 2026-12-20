"""The fixed port table: every service's listening port, one number each.

Health daemons without a supplied override use the defaults derived in
`base.host.env.health_ports`. The numbers 8103, 8107 to 8110, 8116 and 8117 to
8122 belong to retired slots and are reserved.

Tests never use these numbers: every port a test binds or dials comes from the
kernel or from a private range above 21000, and `meiva_meta_harness/cluster/tests/test_fixed_ports.py`
keeps the whole table below it.
"""

from __future__ import annotations

# NOT in any offset order, and "the next number after the last line" is a
# booby trap: it once produced 8113 for `agent_host`, which `ops` already held,
# and the whole suite passed because nothing checked this table for duplicates.
# Two defaults on the same port would leave one daemon unable to bind.
# Pick a number no other entry holds.
# `test_fixed_ports_are_unique` fails the run if you don't.
FIXED_PORTS: dict[str, int] = {
    "gateway": 8000,
    "frontend": 3000,
    "app": 3001,
    "memory_indexer": 8105,
    "ops": 8113,
    "browser": 9222,
    "permissions_helper": 9223,
    "postgres": 5433,
    "redis": 6380,
    "pgbouncer": 6433,
    "agent_host": 8114,
    # The memory search service's TCP port (not a health port — its healthcheck
    # probes the real /search endpoint).
    "memory_search": 19531,
}

DEFAULT_MEMORY_SEARCH_URI = f"http://127.0.0.1:{FIXED_PORTS['memory_search']}"
