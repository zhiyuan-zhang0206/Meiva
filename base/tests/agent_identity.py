# The identity tests bind for "agent number N": a fixed UUID and a workspace under `home`, created
# because the host registers a workspace that exists. Without a `home` it is the suite's own.

from pathlib import Path

from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.paths import agent_workspace_path
from base.paths.home import resolve_meiva_home
from base.tests.agent_ids import agent_uuid


def fixture_workspace(number: int, home: Path | None = None) -> Path:
    return agent_workspace_path(resolve_meiva_home() if home is None else home, agent_uuid(number))


def fixture_identity(
    number: int | None,
    *,
    owns_loop: bool = True,
    actor: str | None = None,
    home: Path | None = None,
) -> AgentIdentity:
    if number is None:
        return AgentIdentity(None, owns_loop, actor)
    workspace = fixture_workspace(number, home)
    workspace.mkdir(parents=True, exist_ok=True)
    return AgentIdentity(agent_uuid(number), owns_loop, actor)


__all__ = ["fixture_identity", "fixture_workspace"]
