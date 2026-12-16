from __future__ import annotations

from base.paths import meiva_home
from services.supervision.roster import composition


def test_exec_host_is_retired_from_pg_free_roster() -> None:
    by_session = {s.session: s for s in composition.build_services(home=meiva_home())}
    assert "exec-host" not in by_session


def test_computer_mcp_does_not_require_postgres() -> None:
    by_session = {s.session: s for s in composition.build_services(home=meiva_home())}
    assert by_session["computer-mcp"].requires_db is False
