# meiva:note
# What a node lifecycle decides, as values: whether its body gets a stall probe and when each
# half fires. The lifecycle shell arms the timers.
# meiva:link meiva_harness/agent/graph/docs/node-lifecycle.md

from __future__ import annotations

from dataclasses import dataclass


# meiva:note
# The stall probe's tuning: the threshold after which a node body counts as stalled (0 disables
# the probe) and how long after the task dump the thread dump follows. The two writers share one
# stderr from different threads, so the stagger keeps their output from interleaving.
@dataclass(frozen=True)
class StallConfig:
    threshold_s: float
    thread_dump_stagger_s: float = 2.0


@dataclass(frozen=True)
class StallProbe:
    task_dump_after_s: float
    thread_dump_after_s: float


# meiva:note
# The claim node parks in the idle wait for hours, so arming the probe there would dump on every
# idle period. Nodes run one at a time, so the one process-global timer the probe uses never collides.
_PARKING_NODES = ("claim",)


# meiva:note
# The probe a node body gets: none below a positive threshold or for an exempt node, otherwise
# the task dump at the threshold and the thread dump one stagger later.
def stall_probe(node_name: str, config: StallConfig) -> StallProbe | None:
    if config.threshold_s <= 0 or node_name in _PARKING_NODES:
        return None
    return StallProbe(
        task_dump_after_s=config.threshold_s,
        thread_dump_after_s=config.threshold_s + config.thread_dump_stagger_s,
    )
