from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from base.api_contracts.harness.arp.events import ContextCompacted
from meiva_meta_harness.harness.cancel import spawned_since
from meiva_meta_harness.harness.codex.frames import (
    JsonObject,
    JsonRpcError,
    RequestParams,
    TransportClosedError,
    as_object,
    as_text,
)
from meiva_meta_harness.harness.codex.mapping import TurnFields
from meiva_meta_harness.harness.process import ChildProbe, snapshot
from meiva_meta_harness.harness.session import BackgroundItem
from meiva_meta_harness.harness.session.failure import CompactCompletion, HarnessCompactError

type RequestCall = Callable[[str, RequestParams], Awaitable[JsonObject]]

# meiva:note
# The app-server operations outside a turn: asking the thread to compact and holding the
# compaction turn's state until both the completed `contextCompaction` item and the completed turn
# confirm it. The request shape is verified in the 0.166.0 schema; an unknown method reports that
# minimum version.
# meiva:link meiva_meta_harness/harness/codex/docs/codex.md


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
# A command item still `inProgress` is pending only while the process tree agrees: the
# app-server's descendants beyond those it had when it started. An app-server whose tree
# cannot be observed (no pid) is taken at its word, because forgetting a live command is the
# failure this exists to prevent.
# meiva:link meiva_meta_harness/harness/codex/docs/codex.md
def pending_commands(
    items: tuple[BackgroundItem, ...],
    *,
    pid: int | None,
    probe: ChildProbe,
    start_tree: dict[int, str],
) -> tuple[BackgroundItem, ...]:
    if not items or pid is None:
        return items
    grown = spawned_since(snapshot(probe, pid), start_tree)
    return items if grown else ()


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
