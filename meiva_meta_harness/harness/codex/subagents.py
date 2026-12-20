from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from base.host.boundary.json_values import is_object_list
from meiva_meta_harness.harness.codex.config import CHILD_SILENCE_SECONDS
from meiva_meta_harness.harness.codex.frames import RequestParams, as_object, as_text
from meiva_meta_harness.harness.session import BackgroundItem, BackgroundKind, describe

# meiva:note
# A parent `spawnAgent` call names the child threads it owns in its completed item's
# `receiverThreadIds`. Their frames update background work state.
# A child that is working holds the session: it lives in the app-server, so closing the app-server
# would end it. It counts from the spawn call that named it (unless that call already reports it
# finished, or its own end was seen before the call) until it goes idle or fails: its own
# `turn/completed`, a `thread/status/changed` that is not `active`, an `error` that will not be retried,
# or the parent's `closeAgent` call. A child's `turn/started` or an `active` status reopens it, because
# a finished child can be given more work. Every frame of a known child restarts the silence bound.
# After `CHILD_SILENCE_SECONDS` without a frame, the child no longer holds the session.
# meiva:link meiva_meta_harness/harness/docs/background-work.md
_FINISHED = frozenset({"completed", "errored", "shutdown", "interrupted", "notFound"})
_LABEL_LIMIT = 100
_ENDED_REMEMBERED = 64


@dataclass(frozen=True, slots=True)
class Child:
    thread: str
    label: BackgroundItem
    seen_at: float
    working: bool


@dataclass(frozen=True, slots=True)
class SubagentThreads:
    children: tuple[Child, ...] = ()
    # meiva:note
    # A child that ended before the parent's spawn completed starts in the finished state.
    ended_early: tuple[str, ...] = ()

    def background(self, now: float) -> tuple[BackgroundItem, ...]:
        return tuple(
            child.label
            for child in sorted(self.children, key=lambda c: c.thread)
            if child.working and now - child.seen_at < CHILD_SILENCE_SECONDS
        )

    def learned(
        self, method: str, params: RequestParams, *, session_id: str | None, now: float
    ) -> SubagentThreads:
        state = self
        if method == "item/completed" and session_id is not None:
            state = self._with_spawned(params, session_id, now)._with_closed(params, session_id)
        thread = as_text(params.get("threadId"))
        if thread is None or thread == session_id:
            return state
        if not any(child.thread == thread for child in state.children):
            return state._with_unknown(method, thread, params)
        return state._with_child_frame(method, thread, params, now)

    def _with_spawned(self, params: RequestParams, session_id: str, now: float) -> SubagentThreads:
        item = as_object(params.get("item"))
        call_id = as_text(item.get("id"))
        threads = _receivers(params, item, session_id, tool="spawnAgent")
        known = {child.thread for child in self.children}
        added = tuple(t for t in threads if t not in known)
        if not call_id or not added:
            return self
        description = describe(as_text(item.get("prompt")) or "sub-agent", limit=_LABEL_LIMIT)
        states = as_object(item.get("agentsStates"))
        adopted = tuple(
            Child(
                thread=thread,
                label=BackgroundItem(
                    BackgroundKind.AGENT,
                    description,
                    item_id=thread,
                    started_at=now,
                ),
                seen_at=now,
                working=thread not in self.ended_early
                and as_text(as_object(states.get(thread)).get("status")) not in _FINISHED,
            )
            for thread in added
        )
        return replace(
            self,
            children=(*self.children, *adopted),
            ended_early=tuple(t for t in self.ended_early if t not in added),
        )

    def _with_closed(self, params: RequestParams, session_id: str) -> SubagentThreads:
        item = as_object(params.get("item"))
        threads = _receivers(params, item, session_id, tool="closeAgent")
        return self._mapped(lambda c: replace(c, working=False) if c.thread in threads else c)

    def _mapped(self, change: Callable[[Child], Child]) -> SubagentThreads:
        return replace(self, children=tuple(change(child) for child in self.children))

    def _with_unknown(self, method: str, thread: str, params: RequestParams) -> SubagentThreads:
        ended = _ends(method, params)
        if ended is None:
            return self
        rest = tuple(t for t in self.ended_early if t != thread)
        if not ended:
            return replace(self, ended_early=rest)
        return replace(self, ended_early=(*rest, thread)[-_ENDED_REMEMBERED:])

    def _with_child_frame(
        self, method: str, thread: str, params: RequestParams, now: float
    ) -> SubagentThreads:
        ended = _ends(method, params)

        def change(child: Child) -> Child:
            if child.thread != thread:
                return child
            if ended is None:
                return replace(child, seen_at=now)
            return replace(child, seen_at=now, working=not ended)

        return self._mapped(change)


# meiva:note
# The threads a parent's `collabAgentToolCall` of the named tool names, or none when the item is not
# one of the parent's own.
def _receivers(
    params: RequestParams, item: RequestParams, session_id: str, *, tool: str
) -> tuple[str, ...]:
    threads = item.get("receiverThreadIds")
    if (
        params.get("threadId") != session_id
        or item.get("type") != "collabAgentToolCall"
        or item.get("tool") != tool
        or not is_object_list(threads)
    ):
        return ()
    return tuple(t for t in threads if isinstance(t, str))


# meiva:note
# What a child frame says about whether its thread is working: True for an end (a finished or failed
# turn, an error that will not be retried, a status that is not `active`), False for a start (`turn/started`
# or an `active` status), None for a frame that says nothing about it.
def _ends(method: str, params: RequestParams) -> bool | None:
    if method == "turn/started":
        return False
    if method == "turn/completed":
        return as_object(params.get("turn")).get("status") != "inProgress"
    if method == "error":
        return None if bool(params.get("willRetry", False)) else True
    if method == "thread/status/changed":
        return as_text(as_object(params.get("status")).get("type")) != "active"
    return None
