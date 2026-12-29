from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from uuid import UUID

from base.paths import workspaces_path
from mmhr.agent_host.invocation.host_runtime.birth import BirthRequest
from mmhr.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    read_config,
)
from mmhr.agent_host.invocation.host_runtime.registry.host_registry import (
    agent_row,
)
from mmhr.agent_host.invocation.host_runtime.registry_store import upsert_rows
from mmhr.deploy_tools.composition.tests.host.birth_fixture import (
    birth_fixture,
    fixture_fleet,
    fixture_registry,
)
from mmhr.domain.peer_contract.tests.ids import AGENT


def bulk_agent(index: int) -> UUID:
    return UUID(f"0191a000-0000-7000-8000-{index:012x}")


def seeded_home(tmp_path: Path, *, agents: int, active: int = 0) -> tuple[BirthRequest, HostConfig]:
    """A home whose bootstrap `host.json` sits beside a seeded host.db roster."""
    request, original = birth_fixture(tmp_path)
    base = read_config(request.config, home=request.home)
    workspaces = request.home / "workspaces"
    workspaces.mkdir(exist_ok=True)
    configured: list[AgentConfig] = [original]
    for index in range(agents):
        agent = bulk_agent(index)
        workspace = workspaces / str(agent)
        workspace.mkdir()
        configured.append(
            AgentConfig(
                agent=agent,
                activate=index < active,
                model="claude-fixture",
            )
        )
    if configured[1:]:
        with fixture_registry(request.home).write() as conn:
            _ = upsert_rows(conn, [agent_row(entry) for entry in configured[1:]])
    _ = fixture_fleet(
        request.home / "state",
        (AGENT, 42),
        *((bulk_agent(index), 1000 + index) for index in range(agents)),
    )
    expected = HostConfig.model_validate(
        {
            **base.model_dump(exclude_unset=True),
            "agents": configured,
        }
    )
    assert request.config.stat().st_size < 2048
    return request, expected


def store_legacy_workspace_fields(database: Path, home: Path) -> None:
    """Restore the fields a pre-v14 Host would have saved before downgrading a fixture."""
    with closing(connect(database)) as conn, conn:
        _ = conn.execute(
            "UPDATE host_agent_registry "
            "SET entry_json = json_set(entry_json, '$.workspace', ? || '/' || agent_uuid)",
            (str(workspaces_path(home)),),
        )
