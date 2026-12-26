from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from base.lm.harness.codex.frames import as_object, as_text
from base.lm.harness.session import BackgroundItem, BackgroundKind, describe

# meiva:note
# The commands a Codex thread has started and not seen finish, read from `item/started` and
# `item/completed` for `commandExecution` items. A command the model starts as a long-running
# `unified_exec` session outlives its turn: the turn completes with the item still `inProgress`, and
# the app-server keeps the process until it exits. Only the sources that start a command count
# (`agent`, `unifiedExecStartup`); a user shell command and a poll or write to a session already
# running are interactions, not new work. A turn that ended interrupted or failed took its commands
# with it (the interrupt sweeps them), so its open items are dropped rather than kept as ghosts.
# The app-server does emit `item/completed` for such a command when it ends after its turn
# (recorded on Codex 0.166: status completed, about 37 s after the turn for a 40 s sleep); the session
# still checks the process tree before it reports an item as pending, so an item whose completion
# never arrives cannot keep a session alive.
# meiva:link base/lm/harness/codex/docs/codex.md
_COUNTED_SOURCES = frozenset({"agent", "unifiedExecStartup"})
_COMMAND_LIMIT = 100


def started_at_seconds(
    item: Mapping[str, object], params: Mapping[str, object] | None = None
) -> float | None:
    raw = item.get("startedAtMs")
    if type(raw) is not int or raw < 0:
        raw = None if params is None else params.get("startedAtMs")
    return raw / 1000.0 if type(raw) is int and raw >= 0 else None


def _resolve_command_started_at(
    existing: BackgroundItem | None,
    *,
    started_at: float | None,
    now: float | None,
) -> float | None:
    if started_at is not None:
        return started_at
    if existing is not None and existing.started_at is not None:
        return existing.started_at
    return now


@dataclass(frozen=True, slots=True)
class OpenCommands:
    entries: tuple[tuple[str, str | None, BackgroundItem], ...] = ()

    def seen(
        self,
        phase: str,
        turn_name: str | None,
        payload: Mapping[str, object],
        *,
        started_at: float | None = None,
        now: float | None = None,
    ) -> OpenCommands:
        item = as_object(payload)
        if as_text(item.get("type")) != "commandExecution":
            return self
        item_id = as_text(item.get("id"))
        if not item_id:
            return self
        existing = next((entry[2] for entry in self.entries if entry[0] == item_id), None)
        rest = tuple(entry for entry in self.entries if entry[0] != item_id)
        if phase == "completed":
            return OpenCommands(rest)
        status = as_text(item.get("status"))
        if status not in (None, "inProgress") or as_text(item.get("source") or "agent") not in (
            _COUNTED_SOURCES
        ):
            return OpenCommands(rest)
        command = describe(as_text(item.get("command")) or "", limit=_COMMAND_LIMIT)
        resolved_started_at = _resolve_command_started_at(existing, started_at=started_at, now=now)
        label = BackgroundItem(
            BackgroundKind.COMMAND,
            command or "command",
            item_id=item_id,
            started_at=resolved_started_at,
        )
        return OpenCommands((*rest, (item_id, turn_name, label)))

    def turn_ended(self, turn_name: str | None, *, survived: bool) -> OpenCommands:
        if survived:
            return self
        return OpenCommands(tuple(entry for entry in self.entries if entry[1] != turn_name))

    @property
    def items(self) -> tuple[BackgroundItem, ...]:
        return tuple(entry[2] for entry in self.entries)
