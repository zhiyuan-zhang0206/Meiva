from pathlib import Path
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_runtime.birth import BirthRequest
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    RouteConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    agent_row,
    route_row,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import upsert_rows
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    birth_fixture,
    fixture_registry,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT


def bulk_agent(index: int) -> UUID:
    return UUID(f"0191a000-0000-7000-8000-{index:012x}")


def seeded_home(
    tmp_path: Path, *, agents: int, routes: int, active: int = 0
) -> tuple[BirthRequest, HostConfig]:
    """A home whose bootstrap `host.json` sits beside a seeded host.db roster."""
    request, original = birth_fixture(tmp_path)
    base = read_config(request.config, home=request.home)
    workspaces = request.home / "bulk-workspaces"
    workspaces.mkdir()
    configured: list[AgentConfig] = [original]
    for index in range(agents):
        agent = bulk_agent(index)
        workspace = workspaces / str(agent)
        workspace.mkdir()
        configured.append(
            AgentConfig(
                agent=agent,
                workspace=workspace,
                activate=index < active,
                model="claude-fixture",
                host_node="mini",
            )
        )
    remote = [
        RouteConfig(agent=agent, host_node="air")
        for agent in (UUID(f"0192a000-0000-7000-8000-{index:012x}") for index in range(routes))
    ]
    registry = fixture_registry(request.home)
    with registry.write() as conn:
        rows = [
            *(agent_row(entry, "configured") for entry in configured[1:]),
            *(route_row(route) for route in remote),
        ]
        if rows:
            _ = upsert_rows(conn, rows, recorded_at=registry.recorded_at())
        _ = conn.executemany(
            "INSERT INTO host_agent_numbers (agent, alias) VALUES (?, ?)",
            [
                (str(AGENT), 42),
                *((str(bulk_agent(index)), 1000 + index) for index in range(agents)),
            ],
        )
    expected = HostConfig.model_validate(
        {
            **base.model_dump(exclude_unset=True),
            "agents": configured,
            "routes": remote,
        }
    )
    assert request.config.stat().st_size < 2048
    return request, expected
