"""Apply the selected daemon's history tail and live notifications to the outbox."""

from dataclasses import dataclass, replace

from base.api_contracts.external_bridge.wire import BridgeStatus
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.codex.desktop import DesktopPage, DesktopSession, DesktopTurn, thread_status
from base.lm.harness.codex.frames import as_object

from .codex_projection import project_frame, project_turn
from .codex_state import CodexState


@dataclass(slots=True)
class CodexDriver:
    session: DesktopSession
    state: CodexState
    status: AttachedRunStatus = "unavailable"
    active_turn: str | None = None

    def publish_status(self) -> None:
        with self.state.edit() as edit:
            if self.status != edit.point.status:
                edit.payloads.append(BridgeStatus(status=self.status))
                edit.point = replace(edit.point, status=self.status)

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
                if method in {"turn/started", "turn/completed"}:
                    turn = DesktopTurn.model_validate(as_object(params.get("turn")))
                    was_active = self.active_turn == turn.id
                    self._observe_turn(turn)
                    if turn.status == "inProgress":
                        self.status = "running"
                    elif was_active:
                        self.status = "idle"
                if method == "thread/status/changed":
                    self.set_status(busy=thread_status(params.get("status")) == "active")

    def set_status(self, *, busy: bool) -> None:
        self.status = "running" if busy else "idle"
        if not busy:
            self.active_turn = None
