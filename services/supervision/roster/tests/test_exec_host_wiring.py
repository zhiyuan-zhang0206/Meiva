from __future__ import annotations

from base.paths import meiva_home
from services.supervision.roster import composition, service_spec


def test_exec_host_is_retired_from_pg_free_roster() -> None:
    by_session = {s.session: s for s in composition.build_services(home=meiva_home())}
    assert "exec-host" not in by_session


def test_agent_host_and_computer_mcp_do_not_require_postgres() -> None:
    by_session = {s.session: s for s in composition.build_services(home=meiva_home())}
    agent_host = by_session["agent-host"]
    computer_mcp = by_session["computer-mcp"]
    assert agent_host.requires_db is False
    assert service_spec.profile_marker(agent_host) == "agent"
    assert computer_mcp.requires_db is False
