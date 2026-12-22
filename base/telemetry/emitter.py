"""`emit()`: one named event as one line of this process's local log.

An event is a named log record. It goes through `base.log` like every other record, so it lands
in whatever file sinks the process opened (`<name>.log`, `agent-<N>.log`, the host's
`host.jsonl`) and nowhere else: there is no queue, no export and no receipt. A process that opened
no sink writes nowhere, as it does for any other log line.

The module also holds the two process facts the usage ledger reads: the clock a boot seam binds
(`bind_process_clock`, read by `process_now`) and the agent an exec child runs for
(`bind_process_agent`, read by `ambient_agent_id`).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TypedDict, get_args
from uuid import UUID

from base.api_contracts.agent_contract import Category, Level
from base.log import logger

__all__ = [
    "Category",
    "Level",
    "ambient_agent_id",
    "bind_process_agent",
    "bind_process_clock",
    "bind_process_clock_if_unbound",
    "emit",
    "process_now",
    "process_state",
    "report_sink_failure",
]

_CATEGORIES: frozenset[str] = frozenset(get_args(Category))
_LOG_LEVELS: Mapping[str, str] = {
    "debug": "DEBUG",
    "info": "INFO",
    "warning": "WARNING",
    "error": "ERROR",
    "critical": "CRITICAL",
}


class ProcessState(TypedDict):
    agent_id: UUID | None
    now: Callable[[], datetime] | None


process_state: ProcessState = {"agent_id": None, "now": None}


# meiva:note
# Write one event as one log record: `event` names it, the attributes ride in the message as one
# JSON object (so a flat JSON sink, which keeps only `msg`, still carries them) and in `extra`
# under `event_attributes` (so a serialized sink keeps them structured). An unknown category or
# level is the caller's bug and raises; nothing else about the event is checked.
def emit(
    category: Category,
    event_name: str,
    *,
    level: Level = "info",
    agent_id: UUID | None = None,
    source: str = "system",
    target_agent_id: int | UUID | None = None,
    attributes: Mapping[str, object] | None = None,
) -> None:
    if category not in _CATEGORIES:
        raise ValueError(f"emit() got unknown category {category!r}")
    log_level = _LOG_LEVELS.get(level)
    if log_level is None:
        raise ValueError(f"emit() got unknown level {level!r}")
    if not event_name:
        raise ValueError("emit() needs an event name")
    fields = dict(attributes or {})
    extra: dict[str, object] = {
        "event": event_name,
        "event_category": category,
        "event_source": source,
        "event_attributes": fields,
    }
    if agent_id is not None:
        extra["agent_id"] = str(agent_id)
    if target_agent_id is not None:
        extra["target_agent_id"] = str(target_agent_id)
    body = json.dumps(fields, default=str, ensure_ascii=False, sort_keys=True)
    logger.bind(**extra).opt(depth=1).log(log_level, "{} {}", event_name, body)


# meiva:note
# A best-effort side channel (billing, plugin activation) failed and the caller carries on without
# it: say so with the traceback, the first time and every 50th time per `sink`, so a seam that
# fails on every call is loud without flooding the log.
_sink_failures: dict[str, int] = {}


def report_sink_failure(sink: str, exc: BaseException) -> None:
    n = _sink_failures[sink] = _sink_failures.get(sink, 0) + 1
    if n == 1 or n % 50 == 0:
        logger.opt(exception=exc).warning(
            "[best-effort] {sink} failed ({n} time(s) in this process; the first and every 50th "
            "are reported); carrying on without it: {err}",
            sink=sink,
            n=n,
            err=repr(exc),
        )


# meiva:note
# The clock this process stamps its usage rows with. A boot seam builds its clock and hands it in;
# nothing here reads one. A process that bound none and asks for the time fails loudly instead of
# reading the host clock behind its boot's back.
def bind_process_clock(now: Callable[[], datetime]) -> None:
    process_state["now"] = now


# meiva:note
# Bind `now` only when this process has no clock yet; True when this call bound it. An entry that
# runs after the process bound its own clock (the exec child, a schedule runner) must not replace it.
def bind_process_clock_if_unbound(now: Callable[[], datetime]) -> bool:
    if process_state["now"] is not None:
        return False
    process_state["now"] = now
    return True


def process_now() -> datetime:
    now = process_state["now"]
    if now is None:
        raise RuntimeError(
            "this process bound no clock: a boot seam hands one to `bind_process_clock`, and none "
            "has run here"
        )
    return now()


# meiva:note
# The agent this process runs for, bound once by the exec child for its agent; None in a process
# that owns no agent. Usage rows of a call that names no agent are attributed to it.
def bind_process_agent(agent_id: UUID) -> None:
    process_state["agent_id"] = agent_id


def ambient_agent_id() -> UUID | None:
    return process_state["agent_id"]
