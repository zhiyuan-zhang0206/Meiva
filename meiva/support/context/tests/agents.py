# The identity tests bind for "agent number N": a fixed UUID and a workspace under `home`, created
# because the host registers a workspace that exists. Without a `home` it is the suite's own.

from pathlib import Path
from uuid import UUID

from base.paths.home import resolve_meiva_home
from meiva.support.context.identity import AgentIdentity


def agent_uuid(number: int) -> UUID:
    return UUID(f"01900000-0000-7000-8000-{number:012d}")


def fixture_workspace(number: int, home: Path | None = None) -> Path:
    return (resolve_meiva_home() if home is None else home) / "workspaces" / str(number)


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
    return AgentIdentity(agent_uuid(number), owns_loop, actor, workspace)


__all__ = ["agent_uuid", "fixture_identity", "fixture_workspace"]
