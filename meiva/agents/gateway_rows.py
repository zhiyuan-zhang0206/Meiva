# meiva:note
# Gateway JSON -> SDK types: the one place that turns a reply row into an
# public `AgentRow` type. The gateway client
# answers `dict[str, object]`, so every field arrives here as `object`; these
# readers decide what a row may contain, and a wrong-typed field raises with
# its name instead of flowing on as a wrong-typed value.
# meiva:link meiva/agents/docs/agents.md

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, assert_never

from base.api_contracts.agent_contract import AgentStatus
from base.host.boundary.json_values import is_object_dict, is_object_list
from meiva.agents import row_text

__all_for_meiva__ = [
    "AgentDirectoryPage",
    "AgentRow",
    "object_rows",
    "row_from_dict",
]


@dataclass
class AgentRow:
    agent_id: int
    label: str | None
    status: Literal["running", "idling"]
    spawner: str
    machine: str
    last_active_at: datetime
    display_to_user: bool = True

    def __str__(self) -> str:
        label_part = f"{self.label} " if self.label else ""
        return (
            f"#{self.agent_id} {label_part} {self.status}  machine={self.machine}"
            f"  last_active={_relative_time(self.last_active_at)}"
        )


@dataclass
class AgentDirectoryPage:
    """One page, newest agent IDs first. Pass `next_cursor` as `before_id`
    with the same filters to read the next page; None means no more results.
    """

    agents: list[AgentRow]
    next_cursor: int | None
    scope: Literal["complete", "configured"] = "complete"
    uncovered_legacy_count: int = 0


def _relative_time(dt: datetime) -> str:
    """Convert a datetime into a human-readable relative time string."""
    from meiva.sdk_surface.settings import clock

    current_clock = clock()
    zone = current_clock.zone()
    now = current_clock.now().astimezone(zone)
    return row_text.relative_age(dt.astimezone(zone), now=now)


# meiva:note
# The gateway client hands back `dict[str, object]` rows, so every field reaches
# this module as `object`. These readers are the one place that decides what a
# row may contain: a field of the wrong type raises with its name instead of
# flowing on as a wrong-typed value.
def text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string, got {type(value).__name__}")
    return value


def optional_text(value: object, name: str) -> str | None:
    if value is None:
        return None
    return text(value, name)


def integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}")
    return value


def optional_integer(value: object, name: str) -> int | None:
    if value is None:
        return None
    return integer(value, name)


def boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a boolean, got {type(value).__name__}")
    return value


def timestamp(value: object, name: str) -> datetime:
    return datetime.fromisoformat(text(value, name))


def agent_status(value: object) -> Literal["running", "idling"]:
    status = AgentStatus(text(value, "status"))
    match status:
        case AgentStatus.RUNNING:
            return "running"
        case AgentStatus.IDLING:
            return "idling"
    assert_never(status)


def object_rows(value: object, name: str) -> list[Mapping[str, object]]:
    """A JSON array of objects; one wrong entry refuses the whole row list."""
    if not is_object_list(value):
        raise TypeError(f"{name} must be a list, got {type(value).__name__}")
    rows: list[Mapping[str, object]] = []
    for index, row in enumerate(value):
        if not is_object_dict(row):
            raise TypeError(f"{name}[{index}] must be an object, got {type(row).__name__}")
        rows.append(row)
    return rows


def row_from_dict(data: Mapping[str, object]) -> AgentRow:
    """One agent row → AgentRow dataclass."""
    return AgentRow(
        agent_id=integer(data["agent_id"], "agent_id"),
        label=optional_text(data.get("label"), "label"),
        status=agent_status(data["status"]),
        spawner=text(data["spawner"], "spawner"),
        machine=text(data["machine"], "machine"),
        last_active_at=timestamp(data["last_active_at"], "last_active_at"),
        display_to_user=boolean(data.get("display_to_user", True), "display_to_user"),
    )
