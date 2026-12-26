"""Stable element ids for the accessibility tools.

The helper numbers each walk's nodes afresh ("raw ids") but stamps every node
with a path fingerprint (role + identifier/title + ordinal among same-keyed
siblings, chained down from the window). This module gives the same element the
same agent-visible id (`eN`) across walks by matching fingerprints, and keeps
the current raw id each stable id can be acted on through.

One table is live per `(agent, pid)` pair, bounded per agent (matching the
helper's per-process cap) and per daemon container. The helper keeps separate
tables per process (`ax_pid_tables_v1`) with globally monotonic raw ids, so a
walk of another process cannot replace a table and an unscoped walk of the same
process makes older raw ids `stale` instead of reassigning them. All of it is
plain data with no I/O — alignment is tested without a desktop.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from uuid import UUID

from meiva_meta_harness.desktop.computer.errors import ComputerUseError
from meiva_meta_harness.host.permissions_helper.client import AxNode

# Entries for elements that left the window are kept so a scrolled-away row
# regains its id when it returns; past this many, the vanished ones are pruned.
_PRUNE_ABOVE = 5000
# Matches the permissions helper's `axTableLimit = 16`: older processes are
# already dropped on the helper side.
DEFAULT_MAX_PIDS = 16
# Bounds retained per-agent AX state in one daemon so short-lived agents cannot
# accumulate tables indefinitely.
DEFAULT_MAX_AGENTS = 64


@dataclass
class AxEntry:
    fp: str
    raw: int | None  # the helper's raw id in the latest walk, None when absent from it


@dataclass
class AxIdTable:
    """Stable ids for one app process (`pid`)."""

    app: str
    pid: int
    helper_pid: int | None = None
    _next: int = field(default=1, init=False)
    _by_fp: dict[str, int] = field(default_factory=dict[str, int], init=False)
    _entries: dict[int, AxEntry] = field(default_factory=dict[int, AxEntry], init=False)

    def align(self, nodes: list[AxNode], *, scoped: bool) -> list[AxNode]:
        """The walk's nodes with `id` / `parent` rewritten to stable ids.

        An unscoped walk is the new truth: elements it did not see lose their raw
        id (acting on them is stale) but keep their stable id reserved. A scoped
        walk only refreshes the subtree it read."""
        if not scoped:
            for entry in self._entries.values():
                entry.raw = None
        stable_of_raw: dict[int, int] = {}
        used: set[int] = set()
        out: list[AxNode] = []
        for node in nodes:
            sid = self._by_fp.get(node["fp"])
            if sid is None or sid in used:
                # New element, or a fingerprint collision inside one walk: a
                # fresh id, never shared and never registered under the fp.
                sid = self._allocate()
                if node["fp"] not in self._by_fp:
                    self._by_fp[node["fp"]] = sid
            used.add(sid)
            self._entries[sid] = AxEntry(fp=node["fp"], raw=node["id"])
            stable_of_raw[node["id"]] = sid
            aligned: AxNode = {**node, "id": sid}
            if "parent" in node:
                aligned["parent"] = stable_of_raw[node["parent"]]
            out.append(aligned)
        self._prune()
        return out

    def require_helper_pid(self, helper_pid: int | None) -> None:
        """Refuse cached raw ids from a different permissions helper instance."""
        if self.helper_pid != helper_pid:
            raise ComputerUseError(
                f"permissions helper restarted since ax_tree of {self.app}: call ax_tree again"
            )

    def entry(self, sid: int) -> AxEntry:
        try:
            return self._entries[sid]
        except KeyError:
            raise ComputerUseError(f"unknown element e{sid}: call ax_tree first") from None

    def raw_of(self, sid: int) -> int:
        """The raw id to act or scope through; the element must be in the latest walk."""
        raw = self.entry(sid).raw
        if raw is None:
            raise ComputerUseError(
                f"element e{sid} is not in the latest ax_tree of {self.app}: call ax_tree again"
            )
        return raw

    def _allocate(self) -> int:
        sid = self._next
        self._next += 1
        return sid

    def _prune(self) -> None:
        if len(self._entries) <= _PRUNE_ABOVE:
            return
        for sid in [sid for sid, e in self._entries.items() if e.raw is None]:
            fp = self._entries.pop(sid).fp
            if self._by_fp.get(fp) == sid:
                del self._by_fp[fp]


class AgentAxSession:
    """One agent's bounded per-PID AX tables, last active PID, and visual boxes."""

    def __init__(self, *, max_pids: int = DEFAULT_MAX_PIDS) -> None:
        self._max_pids = max_pids
        self._tables: OrderedDict[int, AxIdTable] = OrderedDict()
        self.last_pid: int | None = None
        # The latest `include_ocr_gap` boxes, numbered px:N: physical-pixel
        # centers and labels, plus the scale they were measured at. Replaced by
        # every ax_tree call by this agent; only `ax_act` press can use them.
        self.visual: dict[int, tuple[int, int, str]] = {}
        self.visual_scale: float = 1.0

    def table_for(self, app: str, pid: int, *, helper_pid: int | None = None) -> AxIdTable:
        """The live table for this process; a different app or restarted helper
        starts a fresh one so old ids can never address it."""
        existing = self._tables.get(pid)
        if existing is None or existing.app != app or existing.helper_pid != helper_pid:
            existing = AxIdTable(app=app, pid=pid, helper_pid=helper_pid)
            self._tables[pid] = existing
        self._tables.move_to_end(pid)
        while len(self._tables) > self._max_pids:
            _ = self._tables.popitem(last=False)
        self.last_pid = pid
        return existing

    def current(self, app: str | None = None, *, pid: int | None = None) -> AxIdTable:
        """Resolve this agent's table by explicit PID, else app (MRU), else `last_pid`."""
        if pid is not None:
            table = self._tables.get(pid)
            if table is None or (app is not None and table.app != app):
                raise ComputerUseError("no element ids for this app: call ax_tree first")
            return table
        if app is not None:
            for candidate in reversed(self._tables.values()):
                if candidate.app == app:
                    return candidate
            raise ComputerUseError("no element ids for this app: call ax_tree first")
        if self.last_pid is None or self.last_pid not in self._tables:
            raise ComputerUseError("no element ids for this app: call ax_tree first")
        return self._tables[self.last_pid]


class AxSession:
    """Container of bounded per-agent AX sessions."""

    def __init__(
        self,
        *,
        max_agents: int = DEFAULT_MAX_AGENTS,
        max_pids: int = DEFAULT_MAX_PIDS,
    ) -> None:
        self._max_agents = max_agents
        self._max_pids = max_pids
        self._agents: OrderedDict[UUID | None, AgentAxSession] = OrderedDict()

    def for_agent(self, agent_id: UUID | None) -> AgentAxSession:
        """Return the isolated AX session for `agent_id`, maintaining LRU bounds."""
        existing = self._agents.get(agent_id)
        if existing is not None:
            self._agents.move_to_end(agent_id)
            return existing
        session = AgentAxSession(max_pids=self._max_pids)
        self._agents[agent_id] = session
        while len(self._agents) > self._max_agents:
            _ = self._agents.popitem(last=False)
        return session
