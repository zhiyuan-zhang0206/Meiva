from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from base.agents.incarnation.host_sdk import AgentDirectoryRow as AgentRow

__all_for_meiva__ = ["AgentDirectoryPage", "AgentRow"]


@dataclass
class AgentDirectoryPage:
    """One page of peers. Pass next_cursor as before_alias to continue."""

    agents: list[AgentRow]
    next_cursor: int | None
    scope: Literal["complete", "configured"] = "complete"
    uncovered_legacy_count: int = 0
