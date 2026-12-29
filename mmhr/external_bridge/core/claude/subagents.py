"""Which of a Claude Code session's sub-agents still run, and what each of them started.

Claude Code writes a sub-agent's own record and a meta file next to the session's record, at every
depth. Each record is followed with the same reader and tracker as the session's.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path

from base.api_contracts.host.transport.external_bridge import BridgeBackgroundItem
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.session import describe
from base.lm.harness.session.transcript import stamp_of
from base.lm.harness.session.transcript.record_file import scrub

from .liveness import LABEL_LIMIT, ClaudeLivenessTracker
from .tail import RecordTail

# An assistant row that ends a sub-agent's run. A `tool_use` stop goes on.
_FINAL_STOPS = frozenset({"end_turn", "stop_sequence", "max_tokens", "refusal"})
_INTERRUPTED = "[Request interrupted by user"
# What one refresh reads while the records are behind, so the first read of a session with
# hundreds of MB of them does not hold up its timeline and its inbox.
CATCH_UP_BYTES = 32 * 1024 * 1024


def _opt_str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True, slots=True)
class _Meta:
    parent_agent_id: str | None
    tool_use_id: str | None
    description: str
    finished: bool  # `finished` or `stoppedByUser`
    foreground: bool


def _read_meta(path: Path) -> _Meta | None:
    try:
        raw = scrub(object_of(json.loads, path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not is_object_dict(raw):
        return None
    label = (
        _opt_str(raw.get("description"))
        or _opt_str(raw.get("name"))
        or _opt_str(raw.get("agentType"))
    )
    return _Meta(
        parent_agent_id=_opt_str(raw.get("parentAgentId")),
        tool_use_id=_opt_str(raw.get("toolUseId")),
        description=describe(label or "sub-agent", limit=LABEL_LIMIT),
        finished=raw.get("finished") is True or raw.get("stoppedByUser") is True,
        foreground=raw.get("requestShape") == "foreground",
    )


def _ends_run(raw: Mapping[str, object]) -> bool | None:
    """Whether a sub-agent's run stands ended after this row; None for a row that says nothing."""
    message = raw.get("message")
    if not is_object_dict(message):
        return None
    if raw.get("type") == "assistant":
        return message.get("stop_reason") in _FINAL_STOPS
    if raw.get("type") != "user":
        return None
    content = message.get("content")
    if is_object_list(content):
        content = "".join(
            text
            for block in content
            if is_object_dict(block) and isinstance(text := block.get("text"), str)
        )
    return isinstance(content, str) and content.startswith(_INTERRUPTED)


@dataclass(slots=True)
class _Subagent:
    record: RecordTail
    tracker: ClaudeLivenessTracker
    meta: _Meta | None = None
    meta_stamp: int = 0
    record_stamp: tuple[int, int] = (0, 0)  # mtime and size of the record when last read
    started_at: float | None = None
    last_at: float | None = None  # the newest row of its record
    ended: bool = False  # its record ends with a finished run

    def refresh(self, meta_path: Path, budget: int) -> tuple[int, bool]:
        """Read what was appended since the last refresh, about `budget` bytes of it at most.
        An unchanged file is not opened. Returns the bytes read and whether none are left."""
        stamp = meta_path.stat().st_mtime_ns
        if stamp != self.meta_stamp:
            self.meta, self.meta_stamp = _read_meta(meta_path), stamp
        try:
            stat = self.record.path.stat()
        except FileNotFoundError:
            return 0, True
        if (stat.st_mtime_ns, stat.st_size) == self.record_stamp:
            return 0, True
        if self.record.replaced(stat):
            self.record.reset()
            self.tracker.clear()
            self.started_at, self.last_at, self.ended = None, None, False
        read = 0
        while self.record.offset < stat.st_size:
            if read >= budget:
                return read, False
            before = self.record.offset
            block = self.record.next_block(stat)
            if block is None:  # the file changed under the read
                return read, False
            if self.record.offset == before:  # the last row is still being written
                return read, True
            read += self.record.offset - before
            for row in block.rows:
                self._observe(row.row)
        self.record_stamp = (stat.st_mtime_ns, stat.st_size)
        return read, True

    def _observe(self, raw: Mapping[str, object]) -> None:
        parsed = stamp_of(raw.get("timestamp"))
        if parsed is not None:
            at = parsed.timestamp()
            self.started_at = at if self.started_at is None else self.started_at
            self.last_at = at if self.last_at is None else max(self.last_at, at)
        self.tracker.observe_row(raw, ts=self.last_at)
        ends = _ends_run(raw)
        if ends is not None:
            self.ended = ends


def _awaited(agent: _Subagent, parent: ClaudeLivenessTracker, *, parent_running: bool) -> bool:
    """Whether the parent can still wait for a foreground call: it runs, and it got no new prompt
    after the sub-agent's newest row."""
    if not parent_running:
        return False
    return agent.last_at is None or (parent.prompted_at or 0.0) <= agent.last_at


@dataclass(frozen=True, slots=True)
class _View:
    """One report: the sub-agents as their parents link them, and what decides who runs."""

    agents: Mapping[str, _Subagent]
    children: Mapping[str | None, list[str]]
    ended: Mapping[str, float]  # when any record last reported each id ended
    running_commands: frozenset[str]
    since: float | None
    now: float

    def _running(
        self,
        agent: _Subagent,
        agent_id: str,
        *,
        parent: ClaudeLivenessTracker,
        parent_running: bool,
    ) -> bool:
        meta = agent.meta
        if meta is None or meta.finished or agent.ended:
            return False
        if meta.foreground and not _awaited(agent, parent, parent_running=parent_running):
            return False
        if self.since is not None and agent.last_at is not None and agent.last_at < self.since:
            return False  # its record went silent before the process that could hold it began
        return not self._reported_ended(agent, (agent_id, meta.tool_use_id))

    def _reported_ended(self, agent: _Subagent, ids: tuple[str | None, ...]) -> bool:
        """The notice or result that ends it is in its parent's record, or higher up. Rows of
        its own written after that are a later run."""
        at = max(
            (self.ended[one] for one in ids if one is not None and one in self.ended), default=None
        )
        return at is not None and (agent.last_at is None or at >= agent.last_at)

    def items(
        self,
        agent_id: str,
        *,
        parent_id: str | None,
        parent: ClaudeLivenessTracker,
        parent_running: bool,
        visited: set[str],
    ) -> list[BridgeBackgroundItem]:
        """This sub-agent's item and everything below it, parents first. Empty when nothing of it
        runs: an ended sub-agent stays listed only to hold what still runs below it."""
        visited.add(agent_id)
        agent = self.agents[agent_id]
        running = self._running(agent, agent_id, parent=parent, parent_running=parent_running)
        tracker = agent.tracker
        below = [
            *tracker.command_items(self.running_commands, parent_id=agent_id),
            *tracker.monitor_items(self.now, self.since, self.ended, parent_id=agent_id),
            *tracker.schedule_items(self.now, self.since, parent_id=agent_id),
        ]
        for child_id in self.children.get(agent_id, ()):
            if child_id not in visited:
                below += self.items(
                    child_id,
                    parent_id=agent_id,
                    parent=tracker,
                    parent_running=running,
                    visited=visited,
                )
        if agent.meta is None or not (running or below):
            return []
        own = BridgeBackgroundItem(
            kind="agent",
            item_id=agent_id,
            parent_id=parent_id,
            description=agent.meta.description,
            started_at=agent.started_at,
            working=running,
        )
        return [own, *below]


@dataclass(slots=True)
class SubagentRecords:
    """The sub-agent records of one session, each read incrementally. Until they were all read
    once, `caught_up` is False and none of their work is listed: a part read sub-agent would show
    as running after it ended."""

    directory: Path
    cron_zone: tzinfo | None = None
    step_bytes: int = CATCH_UP_BYTES
    caught_up: bool = field(default=False, init=False)
    _agents: dict[str, _Subagent] = field(default_factory=dict[str, _Subagent], init=False)

    def refresh(self) -> None:
        metas = {
            path.name.removesuffix(".meta.json").removeprefix("agent-"): path
            for path in sorted(self.directory.rglob("agent-*.meta.json"))
        }
        for gone in self._agents.keys() - metas.keys():
            del self._agents[gone]
        budget = self.step_bytes
        complete = True
        for agent_id, meta_path in metas.items():
            agent = self._agents.get(agent_id)
            if agent is None:
                record = meta_path.with_name(f"agent-{agent_id}.jsonl")
                agent = self._agents[agent_id] = _Subagent(
                    RecordTail(record), ClaudeLivenessTracker(cron_zone=self.cron_zone)
                )
            read, done = agent.refresh(meta_path, budget)
            budget -= read
            complete = complete and done
        self.caught_up = self.caught_up or complete

    def has_commands(self) -> bool:
        return any(agent.tracker.has_commands() for agent in self._agents.values())

    def endings(self, session: ClaudeLivenessTracker) -> dict[str, float]:
        """Every id any record of the session reports ended, with the latest time."""
        ended: dict[str, float] = {}
        for tracker in (session, *(agent.tracker for agent in self._agents.values())):
            for ident, at in tracker.endings():
                ended[ident] = max(at, ended.get(ident, at))
        return ended

    def items(
        self,
        session: ClaudeLivenessTracker,
        *,
        running_commands: frozenset[str],
        since: float | None,
        now: float,
    ) -> list[BridgeBackgroundItem]:
        """The sub-agents that run or hold running work, at every depth."""
        if not self.caught_up:
            return []
        children: dict[str | None, list[str]] = defaultdict(list)
        for agent_id, agent in self._agents.items():
            parent = None if agent.meta is None else agent.meta.parent_agent_id
            children[parent if parent in self._agents else None].append(agent_id)
        view = _View(
            self._agents,
            children,
            self.endings(session),
            running_commands,
            since,
            now,
        )
        visited: set[str] = set()
        return [
            item
            for agent_id in children[None]
            for item in view.items(
                agent_id, parent_id=None, parent=session, parent_running=True, visited=visited
            )
        ]
