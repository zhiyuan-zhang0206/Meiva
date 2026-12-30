from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import psutil

from base.api_contracts.harness.arp.events import ContextCompacted
from base.lm.harness.codex.frames import (
    JsonObject,
    JsonRpcError,
    RequestParams,
    TransportClosedError,
    as_object,
    as_text,
)
from base.lm.harness.codex.mapping import TurnFields
from base.lm.harness.process import ChildProbe
from base.lm.harness.session import BackgroundItem, BackgroundWork
from base.lm.harness.session.failure import CompactCompletion, HarnessCompactError

type RequestCall = Callable[[str, RequestParams], Awaitable[JsonObject]]

# meiva:note
# The app-server operations outside a turn: asking the thread to compact and holding the
# compaction turn's state until both the completed `contextCompaction` item and the completed turn
# confirm it. The request shape is verified in the 0.166.0 schema; an unknown method reports that
# minimum version.
# meiva:link base/lm/harness/codex/docs/codex.md


def compact_request(thread_id: str) -> tuple[str, JsonObject]:
    return ("thread/compact/start", {"threadId": thread_id})


async def compact_thread(call: RequestCall, thread_id: str) -> None:
    try:
        _ = await call(*compact_request(thread_id))
    except JsonRpcError as exc:
        if exc.code == -32601:
            raise HarnessCompactError(
                "Codex context compaction requires codex app-server 0.166.0 or later"
            ) from exc
        raise HarnessCompactError(f"Codex compaction rejected: {exc}") from exc
    except TransportClosedError as exc:
        raise HarnessCompactError(f"Codex app-server closed during compaction: {exc}") from exc
    except TimeoutError as exc:
        raise HarnessCompactError("Codex compaction request timed out") from exc


async def compact_operation(call: RequestCall, thread_id: str, pending: PendingCompact) -> None:
    try:
        await compact_thread(call, thread_id)
    except HarnessCompactError:
        raise
    except Exception as exc:
        raise HarnessCompactError(f"Codex compaction failed: {exc}") from exc
    await pending.completion.done.wait()
    pending.completion.raise_if_failed()


# meiva:note
# A missing before/after tree cannot corroborate an open command. The resident
# app-server still owns it until a native completion or an observable tree resolves it.
# meiva:link base/lm/harness/codex/docs/codex.md
def pending_commands(
    items: tuple[BackgroundItem, ...],
    *,
    pid: int | None,
    probe: ChildProbe | None,
    start_tree: frozenset[int] | None,
) -> BackgroundWork:
    if not items:
        return BackgroundWork()
    current = command_tree(probe, pid)
    if current is None or start_tree is None:
        return BackgroundWork(unverified=True)
    return BackgroundWork(items if current - start_tree else ())


def command_tree(probe: ChildProbe | None, pid: int | None) -> frozenset[int] | None:
    if pid is None:
        return None
    if probe is not None:
        started = probe.started_at(pid)
        if started is None:
            return None
        try:
            current = frozenset(probe.descendants(pid))
        except OSError:
            return None
        return current if probe.started_at(pid) == started else None
    # The shared cancellation probe collapses observation failures to an empty tree.
    try:
        peer = psutil.Process(pid)
        children = frozenset(child.pid for child in peer.children(recursive=True))
        return children if peer.is_running() else None
    except (psutil.Error, OSError):
        return None


@dataclass(slots=True)
class PendingCompact:
    completion: CompactCompletion = field(default_factory=CompactCompletion)
    turn_name: str | None = None
    item_seen: bool = False
    turn_completed: bool = False

    def owns(self, name: str | None) -> bool:
        return self.turn_name is not None and name == self.turn_name

    def start(self, name: str | None) -> bool:
        if self.turn_name is not None or name is None:
            return False
        self.turn_name = name
        return True

    def fail(self, message: str) -> None:
        self.completion.fail(message)

    def item(self, params: RequestParams, *, completed: bool) -> ContextCompacted | None:
        if not completed:
            return None
        payload = as_object(params.get("item"))
        if as_text(payload.get("type")) != "contextCompaction":
            return None
        self.item_seen = True
        return ContextCompacted(turn_id=None)

    def settle(self) -> None:
        if self.item_seen and self.turn_completed:
            self.completion.mark_confirmed()

    def complete(self, turn: RequestParams) -> None:
        fields = TurnFields.parse(turn)
        if fields.status != "completed" or fields.error_message is not None:
            self.fail(f"Codex compaction failed: {fields.error_message or fields.status}")
            return
        self.turn_completed = True
        if not self.item_seen:
            self.fail("Codex compaction completed without a contextCompaction item")
            return
        if self.completion.compacted:
            self.completion.mark_confirmed()
