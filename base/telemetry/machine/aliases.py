# meiva:note
# The four hostnames recorded in `audit_events.machine`, and the machine each one is.
#
# Measured, not guessed: every entry was verified by joining
# `attributes.spawn.ssh_connection`'s destination address to the `machines` table, and confirmed
# by the `caller.cwd` user of the same rows; each hostname matched exactly one machine across
# 16/16 rows. Two of them look like the wrong machine: `main-mini.local` is
# office-mini and `laptop-air.local` is office-air, so a mapping derived from the
# hostname string would mis-book both.
#
# `EVIDENCE` carries what was checked; `test_identity.py` refuses an entry without it.
#
# A value outside this mapping is passed through unchanged, and `unknown` is never mapped.
# meiva:link docs/conventions/testing.md

from __future__ import annotations

__all__ = ["EVIDENCE", "MACHINES"]

MACHINES: dict[str, str] = {
    "main-mini.local": "main-mini",
    "main-mini.local": "office-mini",
    "laptop-air.local": "laptop-air",
    "laptop-air.local": "office-air",
}

EVIDENCE: dict[str, dict[str, object]] = {
    "main-mini.local": {
        "machine": "main-mini",
        "caller_user": "user",
        "rows": 489,
        "source": "spawn.ssh_connection destination joined to machines.gateway_url",
        "verified_at": "2026-11-04T18:03:00+08:00",
    },
    "main-mini.local": {
        "machine": "office-mini",
        "caller_user": "user",
        "rows": 60,
        "source": "spawn.ssh_connection destination joined to machines.gateway_url",
        "verified_at": "2026-11-04T18:03:00+08:00",
    },
    "laptop-air.local": {
        "machine": "laptop-air",
        "caller_user": "user",
        "rows": 129,
        "source": "spawn.ssh_connection destination joined to machines.gateway_url",
        "verified_at": "2026-11-04T18:03:00+08:00",
    },
    "laptop-air.local": {
        "machine": "office-air",
        "caller_user": "user",
        "rows": 63,
        "source": "spawn.ssh_connection destination joined to machines.gateway_url",
        "verified_at": "2026-11-04T18:03:00+08:00",
    },
}
