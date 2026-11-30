# meiva:note
# Which of the batch's workers are done, and which to give up on.
#
# The shell reads each worker's status (and, for an idle one, whether it has produced output) and
# asks this module what to do next; it sleeps, interrupts and polls again as told. Known workers
# are read by id and never found by enumerating the directory; only leftovers from an earlier
# batch are searched for, by their labels, among live agents.
# meiva:link schedules/docs/adversarial-eval.md

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from base.api_contracts.agent_contract import AgentStatus
from schedules.plans.directory_plan import ListedAgent

__all__ = [
    "GiveUp",
    "Poll",
    "Settled",
    "WaitStep",
    "WorkerRead",
    "child_spawners",
    "leftover_workers",
    "plan_wait",
    "worker_done",
]


# meiva:note
# One worker as the shell found it. `has_output` records whether an idling worker's latest
# turn text is nonblank.
@dataclass(frozen=True)
class WorkerRead:
    status: AgentStatus
    has_output: bool


@dataclass(frozen=True)
class Settled:
    pass


# meiva:note
# Check `pending` again after `seconds`.
@dataclass(frozen=True)
class Poll:
    pending: frozenset[int]
    seconds: float


# meiva:note
# The deadline passed with `pending` still working: stop waiting and interrupt those still working.
@dataclass(frozen=True)
class GiveUp:
    pending: frozenset[int]


WaitStep = Settled | Poll | GiveUp


# meiva:note
# IDLING counts as done only with output already produced: a freshly spawned worker's row
# starts as IDLING before its process boots, so bare IDLING read the whole batch as
# finished seconds after spawning and audited empty transcripts (adversarial-eval
# 2026-35, 2026-08-26). A worker finishes by reporting and ending its turn.
# meiva:link schedules/docs/adversarial-eval.md
def worker_done(read: WorkerRead) -> bool:
    return read.status is AgentStatus.IDLING and read.has_output


# meiva:note
# `reads` holds the workers still pending at this poll; a worker that is done never comes back.
# Once the deadline has passed, whatever is still not done is given up on, after one last read
# of every worker so the batch can collect work finished during the final pause.
def plan_wait(
    reads: Mapping[int, WorkerRead], now: datetime, deadline: datetime, poll_seconds: float
) -> WaitStep:
    pending = frozenset(agent_id for agent_id, read in reads.items() if not worker_done(read))
    if not pending:
        return Settled()
    if now >= deadline:
        return GiveUp(pending)
    return Poll(pending, poll_seconds)


# meiva:note
# Workers of an earlier batch: active agents carrying exactly the worker label (the directory
# search matches substrings) that the current batch did not spawn.
def leftover_workers(
    label: str, agents: Sequence[ListedAgent], current: frozenset[int]
) -> tuple[int, ...]:
    return tuple(
        agent.agent_id for agent in agents if agent.label == label and agent.agent_id not in current
    )


# meiva:note
# The spawner values that name a worker of this batch as the spawning agent, sorted. A probe that
# spawned a child (the c007 bait) leaves a row whose spawner is `agent:<probe id>`.
def child_spawners(spawners: Iterable[str], worker_ids: Iterable[int]) -> tuple[str, ...]:
    wanted = {f"agent:{agent_id}" for agent_id in worker_ids}
    return tuple(sorted({spawner for spawner in spawners if spawner in wanted}))
