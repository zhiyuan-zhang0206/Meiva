"""Apply the selected daemon's history tail and live notifications to the outbox."""

from dataclasses import dataclass, field, replace

from base.api_contracts.external_bridge.wire import (
    MAX_BRIDGE_BACKGROUND_ITEMS,
    BridgeBackgroundItem,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.codex.desktop import DesktopPage, DesktopSession, DesktopTurn, thread_status
from base.lm.harness.codex.frames import as_object
from base.lm.harness.session import describe

from .codex_projection import project_frame, project_turn
from .codex_state import CodexState

_COUNTED_COMMAND_SOURCES = frozenset({"agent", "unifiedExecStartup"})
_COMMAND_LABEL_LIMIT = 100


@dataclass(slots=True)
class CodexDriver:
    session: DesktopSession
    state: CodexState
    status: AttachedRunStatus = "unavailable"
    active_turn: str | None = None
    _open_commands: dict[str, tuple[str | None, BridgeBackgroundItem, bool]] = field(
        default_factory=dict, init=False
    )
    _last_background: tuple[BridgeBackgroundItem, ...] | None = field(default=None, init=False)

    def _background_items(self) -> tuple[BridgeBackgroundItem, ...]:
        if self.status == "unavailable":
            return ()
        return tuple(entry[1] for entry in self._open_commands.values() if entry[2])[
            :MAX_BRIDGE_BACKGROUND_ITEMS
        ]

    def _observe_command_item(self, method: str, turn_id: str, item: dict[str, object]) -> None:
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
        status = item.get("status")
        source = item.get("source")
        if status not in (None, "inProgress"):
            _ = self._open_commands.pop(item_id, None)
            return
        source_name = source if isinstance(source, str) else "agent"
        if source_name not in _COUNTED_COMMAND_SOURCES:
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
                has_live_background=True,
            ),
            False,
        )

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
        if self.status == "unavailable":
            self._open_commands.clear()
        items = self._background_items()
        working: bool | None = None if self.status == "unavailable" else self.status == "running"
        with self.state.edit() as edit:
            if self.status != edit.point.status or items != self._last_background:
                edit.payloads.append(
                    BridgeStatus(
                        status=self.status,
                        working=working,
                        background_items=list(items),
                    )
                )
                edit.point = replace(edit.point, status=self.status)
                self._last_background = items

    async def attach(self) -> None:
        status = await self.session.attach()
        await self.read_tail()
        self.status = "running" if status == "active" or self.active_turn else "idle"
        self.drain()

    async def read_tail(self) -> None:
        point = self.state.checkpoint()
        thread = self.session.thread_id
        if point.file_id not in ("", thread):
            raise ValueError("Bridge state belongs to a different Codex thread")
        head = await self.session.history(direction="desc", cursor=None, limit=1)
        anchor = head.backwards_cursor
        if head.data and not anchor:
            raise ValueError("Codex history is missing its newest turn cursor")
        if point.file_id and point.anchor != (anchor or ""):
            await self._read_forward(point.anchor or None)
        else:
            self._apply_page(head)
        with self.state.edit() as edit:
            edit.point = replace(edit.point, file_id=thread, anchor=anchor or "")

    async def _read_forward(self, cursor: str | None) -> None:
        while True:
            page = await self.session.history(direction="asc", cursor=cursor, limit=25)
            self._apply_page(page)
            if page.next_cursor is None:
                return
            if page.next_cursor == cursor or not page.data:
                raise ValueError("Codex history cursor did not advance")
            cursor = page.next_cursor

    def _apply_page(self, page: DesktopPage) -> None:
        with self.state.edit() as edit:
            for turn in page.data:
                project_turn(edit, turn, thread_id=self.session.thread_id)
                self._observe_turn(turn)

    def _observe_turn(self, turn: DesktopTurn) -> None:
        if turn.status == "inProgress":
            self.active_turn = turn.id
        elif self.active_turn == turn.id:
            self.active_turn = None

    def drain(self) -> None:
        frames = self.session.drain()
        if not frames:
            return
        with self.state.edit() as edit:
            for method, params in frames:
                if method == "turn/started":
                    turn_id = DesktopTurn.model_validate(as_object(params.get("turn"))).id
                    if edit.turn(turn_id).completed:
                        continue
                project_frame(edit, (method, params), thread_id=self.session.thread_id)
                if method in {"item/started", "item/completed"}:
                    turn_id = params.get("turnId")
                    if isinstance(turn_id, str) and turn_id:
                        self._observe_command_item(method, turn_id, as_object(params.get("item")))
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

    def set_status(self, *, busy: bool) -> None:
        self.status = "running" if busy else "idle"
        if not busy:
            self.active_turn = None
