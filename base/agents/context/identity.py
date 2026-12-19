"""Who a process acts as — the identity part of `MeivaContext`.

`AgentIdentity` is a frozen value. The agent host builds one for a turn it serves, the exec child
and a script an agent launched build theirs from a description. `launched_identity` is the one
owner of the identity a host-launched script, schedule or shell reads from its launch environment
(`MEIVA_AGENT_ID`, `MEIVA_SCHEDULE_ID`); such a process never owns the agent loop. Each identity
belongs to its `MeivaContext`: host turns pass it explicitly, and an execution child exposes one
context through `meiva.context`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from base.host.env.agent_env import AGENT_ID_ENV

SCHEDULE_ID_ENV = "MEIVA_SCHEDULE_ID"
SCHEDULED_FOR_ENV = "MEIVA_SCHEDULED_FOR"


def parse_schedule_id(raw: str | None) -> int:
    if raw is None or not raw.strip():
        raise ValueError(f"{SCHEDULE_ID_ENV} is not set")
    try:
        schedule_id = int(raw)
    except ValueError as exc:
        raise ValueError(f"{SCHEDULE_ID_ENV} must be an integer, got {raw!r}") from exc
    if schedule_id <= 0:
        raise ValueError(f"schedule_id must be positive, got {schedule_id}")
    return schedule_id


def _parse_agent_id(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        agent_id = int(raw)
    except ValueError as exc:
        raise ValueError(f"{AGENT_ID_ENV} must be an integer, got {raw!r}") from exc
    if agent_id <= 0:
        raise ValueError(f"agent_id must be positive, got {agent_id}")
    return agent_id


@dataclass(frozen=True)
class AgentIdentity:
    """The agent a process acts as, and what it may do as that agent.

    - `agent_id`: the agent whose work this process attributes its calls to; None for a process
      with no agent (a gateway-hosted schedule). A real id is always >= 1, so None, not 0, is
      "no agent": a premature write then hits a NOT NULL column instead of landing a ghost row.
    - `owns_loop`: True where this process is the agent's own turn path (the exec child, a host
      turn); False in a script the agent launched, which must not compact or restart the agent
      whose identity it carries.
    - `actor`: the provenance principal of a process that acts as something other than an agent
      (`schedule:7`); None derives provenance from the agent id.
    """

    agent_id: int | None
    owns_loop: bool
    actor: str | None = None

    def describe(self) -> dict[str, object]:
        """The JSON form a request envelope carries."""
        return {"agent_id": self.agent_id, "owns_loop": self.owns_loop, "actor": self.actor}

    @classmethod
    def from_description(cls, description: Mapping[str, object]) -> AgentIdentity:
        agent_id = description["agent_id"]
        owns_loop = description["owns_loop"]
        actor = description["actor"]
        if agent_id is not None and not isinstance(agent_id, int):
            raise TypeError(f"identity description agent_id must be an int or None: {agent_id!r}")
        if not isinstance(owns_loop, bool):
            raise TypeError(f"identity description owns_loop must be a bool: {owns_loop!r}")
        if actor is not None and not isinstance(actor, str):
            raise TypeError(f"identity description actor must be a str or None: {actor!r}")
        return cls(agent_id=agent_id, owns_loop=owns_loop, actor=actor)


def launched_identity(env: Mapping[str, str]) -> AgentIdentity | None:
    """The identity a host-launched script, schedule or shell inherits from its launch env.

    A process the host launched as an agent (``MEIVA_AGENT_ID``) or a schedule
    (``MEIVA_SCHEDULE_ID``) acts with ``owns_loop=False``: it is never the agent's own turn path.
    A schedule keeps its ``schedule:<id>`` provenance even when it also names an owner agent.
    """

    agent_id = _parse_agent_id(env.get(AGENT_ID_ENV))
    schedule_id = parse_schedule_id(env.get(SCHEDULE_ID_ENV)) if SCHEDULE_ID_ENV in env else None
    if agent_id is None and schedule_id is None:
        return None
    return AgentIdentity(
        agent_id=agent_id,
        owns_loop=False,
        actor=None if schedule_id is None else f"schedule:{schedule_id}",
    )
