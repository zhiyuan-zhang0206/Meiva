"""What a Host's `/healthz` says beside its identity: the state of everything that is not its core.

The Host answers `/healthz` once its core serves: configuration, `host.db`, delivery, turns and
this port. A side service that is down or an Agent that was not started never makes the answer an
error; whoever checks a Host reads them here and reports them.
"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

type SideServiceState = Literal["starting", "up", "degraded"]


class SideServiceHealth(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    state: SideServiceState
    reason: str | None = None
    """Why it is degraded; the Host tries again by itself."""


class UnstartedAgent(BaseModel):
    model_config = ConfigDict(frozen=True)

    agent: UUID
    reason: str


class HostHealth(BaseModel):
    """The part of the answer a check of the Host reads; the rest names the process."""

    model_config = ConfigDict(frozen=True)

    sha: str | None = None
    side_services: tuple[SideServiceHealth, ...] = ()
    unstarted_agents: tuple[UnstartedAgent, ...] = ()
    no_agent_database_opens: bool = False
    """The Agents here have databases, and this release opened none of them."""

    def services_down(self) -> tuple[str, ...]:
        """The side services that do not work now, one line each; the Host goes on trying."""
        return tuple(
            f"{service.name}: {service.reason or 'still starting'}"
            for service in self.side_services
            if service.state != "up"
        )

    def agents_left_out(self) -> tuple[str, ...]:
        """The Agents this Host could not start, one line each; it tries again when it restarts."""
        return tuple(f"agent {one.agent}: {one.reason}" for one in self.unstarted_agents)
