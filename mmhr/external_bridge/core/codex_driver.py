"""Read Codex history, live frames, model settings and liveness for the Host."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.transport.external_bridge import (
    MAX_BRIDGE_BACKGROUND_ITEMS,
    BridgeBackgroundItem,
    BridgeStatus,
)
from base.lm.harness.codex.desktop import (
    DesktopSession,
    DesktopTurn,
    ThreadStatus,
    thread_status,
    validated_reasoning_effort,
)
from base.lm.harness.codex.frames import as_object, as_text
from base.lm.harness.codex.subagents import SubagentThreads
from base.lm.harness.session import describe

from .codex_projection import project_frame, project_turn
from .codex_reading import CodexReading
from .codex_rollout_settings import CodexRolloutSettings

_COUNTED_COMMAND_SOURCES = frozenset({"agent", "unifiedExecStartup"})
_COMMAND_LABEL_LIMIT = 100


@dataclass(slots=True)
class CodexDriver:
    session: DesktopSession
    reading: CodexReading
    clock: Callable[[], float] | None = None
    serves_cli: bool = False
    status: AttachedRunStatus = "unavailable"
    active_turn: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    _open_commands: dict[str, tuple[str | None, BridgeBackgroundItem, bool]] = field(
        default_factory=dict, init=False
    )
    _subagents: SubagentThreads = field(default_factory=SubagentThreads, init=False)
    _rollout: CodexRolloutSettings | None = field(default=None, init=False)
    _last_background: tuple[BridgeBackgroundItem, ...] | None = field(default=None, init=False)
    _last_model: tuple[str | None, str | None] | None = field(default=None, init=False)

    @property
    def owns_thread(self) -> bool:
        """Whether this App Server belongs to the client that the thread was created in.

        Codex keeps one writer per thread, so another App Server that loads a closed thread locks
        its own client out of it.
        """
        return self.serves_cli == (self.session.source == "cli")

    def _now(self) -> float:
        return self.clock() if self.clock is not None else 0.0

    def _sync_session_metadata(self) -> None:
        if self.session.model is not None:
            self.model = self.session.model
            self.reasoning_effort = self.session.reasoning_effort
        elif self.session.reasoning_effort is not None:
            self.reasoning_effort = self.session.reasoning_effort

    def _sync_rollout_settings(self) -> None:
        """Take the model from the rollout while the App Server has not named one."""
        path = Path(self.session.rollout_path or "")
        if self.model is not None or not path.is_absolute():
            return
        if self._rollout is None or self._rollout.path != path:
            self._rollout = CodexRolloutSettings(path)
        self._rollout.refresh()
        if self._rollout.model is not None:
            self.model, self.reasoning_effort = self._rollout.model, self._rollout.effort

    def _background_items(self) -> tuple[BridgeBackgroundItem, ...]:
        if self.status == "unavailable":
            return ()
        commands = [entry[1] for entry in self._open_commands.values() if entry[2]]
        holding = frozenset(item.parent_id for item in commands if item.parent_id is not None)
        children = self._subagents.background(self._now(), holding=holding)
        listed = {child.item_id for child in children}
        items: list[BridgeBackgroundItem] = []
        for child in children:
            items.append(
                BridgeBackgroundItem(
                    kind=child.kind.value,
                    description=describe(child.description, limit=_COMMAND_LABEL_LIMIT),
                    item_id=child.item_id,
                    started_at=child.started_at,
                    working=child.working,
                    parent_id=child.parent_id,
                )
            )
        # A command of a thread that never was listed hangs at the session.
        items += [
            item if item.parent_id in listed else item.model_copy(update={"parent_id": None})
            for item in commands
        ]
        return tuple(items[:MAX_BRIDGE_BACKGROUND_ITEMS])

    def _command_started_at(
        self, item: dict[str, object], params: dict[str, object]
    ) -> float | None:
        raw_started = item.get("startedAtMs")
        if type(raw_started) is not int:
            raw_started = params.get("startedAtMs")
        if type(raw_started) is int and raw_started >= 0:
            return raw_started / 1000.0
        return self._now() if self.clock is not None else None

    def _observe_command_item(
        self,
        method: str,
        turn_id: str,
        item: dict[str, object],
        params: dict[str, object],
        *,
        parent_id: str | None = None,
    ) -> None:
        if item.get("type") != "commandExecution":
            return
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return
        if method == "item/completed":
            _ = self._open_commands.pop(item_id, None)
            return
        if method != "item/started":
            return
        source = item.get("source")
        source_name = source if isinstance(source, str) else "agent"
        if (
            item.get("status") not in (None, "inProgress")
            or source_name not in _COUNTED_COMMAND_SOURCES
        ):
            _ = self._open_commands.pop(item_id, None)
            return
        raw_cmd = item.get("command")
        label = describe(raw_cmd if isinstance(raw_cmd, str) else "", limit=_COMMAND_LABEL_LIMIT)
        self._open_commands[item_id] = (
            turn_id,
            BridgeBackgroundItem(
                kind="command",
                description=label or "command",
                item_id=item_id,
                parent_id=parent_id,
                started_at=self._command_started_at(item, params),
            ),
            False,
        )

    def _observe_settings(self, method: str, params: dict[str, object]) -> None:
        if method == "thread/settings/updated":
            settings = as_object(params.get("threadSettings"))
            model = as_text(settings.get("model"))
            if model and model.strip():
                self.model = model.strip()
                if "effort" in settings:
                    self.reasoning_effort = validated_reasoning_effort(settings.get("effort"))
            elif "effort" in settings:
                self.reasoning_effort = validated_reasoning_effort(settings.get("effort"))
        elif method == "model/rerouted":
            to_model = as_text(params.get("toModel"))
            if to_model and to_model.strip():
                self.model = to_model.strip()

    def _on_turn_ended(self, turn: DesktopTurn) -> None:
        if turn.status == "completed":
            for item_id, (owner, item, survived) in list(self._open_commands.items()):
                if owner == turn.id and not survived:
                    self._open_commands[item_id] = (owner, item, True)
            return
        for item_id, (owner, _item, _survived) in list(self._open_commands.items()):
            if owner == turn.id:
                del self._open_commands[item_id]

    def publish_status(self) -> None:
        if self.status != "unavailable":
            self._sync_rollout_settings()
        else:
            self._open_commands.clear()
            self._subagents = SubagentThreads()
        items = self._background_items()
        working: bool | None = None if self.status == "unavailable" else self.status == "running"
        model_pair = (self.model, self.reasoning_effort)
        model_changed = model_pair not in (self._last_model, (None, None))
        reading = self.reading
        if self.status == reading.status == "unavailable":
            return
        if self.status != reading.status or items != self._last_background or model_changed:
            reading.unsent.append(
                BridgeStatus(
                    status=self.status,
                    working=working,
                    background_items=list(items),
                    model=self.model,
                    reasoning_effort=self.reasoning_effort,
                )
            )
            reading.status = self.status
            self._last_background = items
            self._last_model = model_pair

    async def attach(self) -> None:
        await self._catch_up(await self.session.attach())

    async def subscribe(self) -> None:
        await self._catch_up(await self.session.subscribe())

    async def _catch_up(self, status: ThreadStatus) -> None:
        self._sync_session_metadata()
        await self.read_tail()
        self._sync_rollout_settings()
        # A closed thread runs nothing, even when its last turn never recorded an end.
        running = status == "active" or (status == "idle" and self.active_turn is not None)
        self.set_status(busy=running)
        self.drain()

    async def read_tail(self) -> None:
        head = await self.session.history(direction="desc", cursor=None, limit=1)
        anchor = head.backwards_cursor
        if head.data and not anchor:
            raise ValueError("Codex history is missing its newest turn cursor")
        seen = self.reading.anchor
        if seen is None and self.reading.host_turn is not None:
            await self._read_since(self.reading.host_turn)
        elif seen is not None and seen != (anchor or ""):
            await self._read_forward(seen or None)
        else:
            self._apply_turns(head.data)
        self.reading.anchor = anchor or ""

    async def _read_since(self, known: str) -> None:
        """Read the turns from `known`, which the Host named, to the newest one."""
        turns: list[DesktopTurn] = []
        cursor: str | None = None
        while True:
            page = await self.session.history(direction="desc", cursor=cursor, limit=25)
            turns.extend(page.data)
            if any(turn.id == known for turn in page.data) or page.next_cursor is None:
                break
            if page.next_cursor == cursor or not page.data:
                raise ValueError("Codex history cursor did not advance")
            cursor = page.next_cursor
        ids = [turn.id for turn in turns]
        newest = turns[: ids.index(known) + 1] if known in ids else turns
        self._apply_turns(newest[::-1])

    async def _read_forward(self, cursor: str | None) -> None:
        while True:
            page = await self.session.history(direction="asc", cursor=cursor, limit=25)
            self._apply_turns(page.data)
            if page.next_cursor is None:
                return
            if page.next_cursor == cursor or not page.data:
                raise ValueError("Codex history cursor did not advance")
            cursor = page.next_cursor

    def _apply_turns(self, turns: Sequence[DesktopTurn]) -> None:
        for turn in turns:
            project_turn(self.reading, turn, thread_id=self.session.thread_id)
            self._observe_turn(turn)

    def _observe_turn(self, turn: DesktopTurn) -> None:
        if turn.status == "inProgress":
            self.active_turn = turn.id
        elif self.active_turn == turn.id:
            self.active_turn = None

    def _drain_children(self) -> None:
        now = self._now()
        for method, params in self.session.drain_child_frames():
            self._subagents = self._subagents.learned(
                method, params, session_id=self.session.thread_id, now=now
            )
            self._observe_child_work(method, params)

    def _observe_child_work(self, method: str, params: dict[str, object]) -> None:
        """A child thread's own commands, which outlive its turn as the session's do."""
        turn_id, thread = params.get("turnId"), as_text(params.get("threadId"))
        if method == "turn/completed":
            self._on_turn_ended(DesktopTurn.model_validate(as_object(params.get("turn"))))
        elif method in {"item/started", "item/completed"} and isinstance(turn_id, str):
            item = as_object(params.get("item"))
            self._observe_command_item(method, turn_id, item, params, parent_id=thread)

    def _apply_parent_frame(self, method: str, params: dict[str, object]) -> None:
        if method == "turn/started":
            turn_id = DesktopTurn.model_validate(as_object(params.get("turn"))).id
            if self.reading.turn(turn_id).completed:
                return
        if method in {"thread/settings/updated", "model/rerouted"}:
            self._observe_settings(method, params)
            return
        project_frame(
            self.reading, (method, params), thread_id=self.session.thread_id, clock=self.clock
        )
        if method in {"item/started", "item/completed"}:
            item = as_object(params.get("item"))
            turn_id = params.get("turnId")
            if isinstance(turn_id, str) and turn_id:
                self._observe_command_item(method, turn_id, item, params)
            self._subagents = self._subagents.learned(
                method, params, session_id=self.session.thread_id, now=self._now()
            )
        if method in {"turn/started", "turn/completed"}:
            turn = DesktopTurn.model_validate(as_object(params.get("turn")))
            was_active = self.active_turn == turn.id
            self._observe_turn(turn)
            if turn.status == "inProgress":
                self.status = "running"
            else:
                self._on_turn_ended(turn)
                if was_active:
                    self.status = "idle"
        if method == "thread/status/changed":
            self.set_status(busy=thread_status(params.get("status")) == "active")

    def drain(self) -> None:
        self._sync_session_metadata()
        frames = self.session.drain()
        # A child is adopted from the item that names it before its own frames are read.
        for method, params in frames:
            if method == "item/started":
                self._subagents = self._subagents.learned(
                    method, params, session_id=self.session.thread_id, now=self._now()
                )
        self._drain_children()
        for method, params in frames:
            self._apply_parent_frame(method, params)

    def set_status(self, *, busy: bool) -> None:
        self.status = "running" if busy else "idle"
        if not busy:
            self.active_turn = None
