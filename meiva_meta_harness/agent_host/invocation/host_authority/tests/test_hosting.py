"""Hosting comes from the current registry."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_authority.hosting import Hosting, read_hosting
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_hosts,
)
from meiva_meta_harness.storage.schemas.host import HOST_DB

_LOCAL = UUID("0190a000-0000-7000-8000-0000000000a1")
_ROUTE = UUID("0190a000-0000-7000-8000-0000000000b2")


def test_reads_hosting_from_the_registry(tmp_path: Path) -> None:
    database = tmp_path / "host.db"
    record_hosts(database, "air", (_LOCAL, "air"), (_ROUTE, "mini"))
    with HOST_DB.read(database, timeout_s=0) as conn:
        assert read_hosting(conn, (_LOCAL, _ROUTE)) == {
            _LOCAL: Hosting("air", active=True),
            _ROUTE: Hosting("mini", active=False),
        }
