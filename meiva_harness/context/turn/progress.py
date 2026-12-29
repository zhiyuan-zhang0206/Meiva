"""Per-agent turn-progress clock: when each agent's turn last showed activity.

A turn blocked inside one tool call, one LLM stream, or the runtime build completes no step for
minutes. This clock records the last moment a turn showed ANY activity (a LangGraph node enter, an
LLM stream chunk, or a completed LLM step), so the host's stall guard can abort a
``graph.ainvoke`` that has been silent for ``MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS``: a turn
that keeps stepping may legitimately run for days, a turn that stops stepping is the failure this
clock exists to bound.

The agent host builds one `TurnProgress` and hands it to the turns it runs
(`HarnessContext.turn_progress`, where the graph's writers mark activity). One host process serves
every local agent, so in-process monotonic timestamps are enough. No locks: every writer runs on
the host's single event loop (LangGraph node tasks, the LLM node, the dispatcher loop), so a dict
operation is atomic with respect to every reader.
"""

from __future__ import annotations

import time
from uuid import UUID


class TurnProgress:
    """agent_id -> the latest activity timestamp (`time.monotonic()`).

    Entries are created at turn start and refreshed on activity; they are small and bounded by
    the number of agents this host has served, so no pruning is warranted: a stale entry for an
    idle agent is never read (the reader runs only while its turn does).
    """

    def __init__(self) -> None:
        self._marked_at: dict[UUID, float] = {}

    def mark(self, agent_id: UUID) -> None:
        """Record that agent ``agent_id``'s turn showed activity right now.

        Called from the graph's node lifecycle (every node enter), stream callback (every LLM
        chunk), and completed-LLM-step persist. It is one assignment with no I/O, so it is safe on
        the hot path. A turn calls it at its start too: a long-idle agent's stale entry would
        otherwise read as "stalled" the moment its next turn begins.
        """
        self._marked_at[agent_id] = time.monotonic()

    def age_s(self, agent_id: UUID) -> float | None:
        """Seconds since the agent's turn last showed activity, or None.

        ``None`` means no turn of this agent has marked progress in this process, which the caller
        treats as "not stale".
        """
        marked_at = self._marked_at.get(agent_id)
        return None if marked_at is None else time.monotonic() - marked_at
