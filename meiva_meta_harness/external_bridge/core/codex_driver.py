"""Apply Codex history tail, live frames, usage, model settings, and liveness to the outbox."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from base.api_contracts.external_bridge.wire import (
    MAX_BRIDGE_BACKGROUND_ITEMS,
    BridgeBackgroundItem,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.lm.harness.codex.desktop import (
    DesktopPage,
    DesktopSession,
    DesktopTurn,
    ThreadStatus,
    thread_status,
    validated_reasoning_effort,
)
from base.lm.harness.codex.frames import as_object, as_text
from base.lm.harness.codex.subagents import SubagentThreads
from base.lm.harness.session import describe

from .codex_projection import project_frame, project_token_usage, project_turn
from .codex_rollout_usage import CodexRolloutUsage
from .codex_state import CodexEdit, CodexState

_COUNTED_COMMAND_SOURCES = frozenset({"agent", "unifiedExecStartup"})
_COMMAND_LABEL_LIMIT = 100
_FINISHED_SUBAGENT_ACTIVITY = frozenset({"completed", "interrupted"})


@dataclass(slots=True)
class CodexDriver:
    session: DesktopSession
    state: CodexState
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
    _rollout_usage: CodexRolloutUsage | None = field(default=None, init=False)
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
        _ = self._ensure_rollout_reader()

    def _ensure_rollout_reader(self) -> CodexRolloutUsage | None:
        raw_path = self.session.rollout_path
        if not raw_path:
            return None
        path = Path(raw_path)
        if not path.is_absolute():
            return None
        if self._rollout_usage is None or self._rollout_usage.path != path:
            self._rollout_usage = CodexRolloutUsage(path, self.session.thread_id, clock=self.clock)
        return self._rollout_usage

    def _has_readable_rollout(self) -> bool:
        reader = self._ensure_rollout_reader()
        return reader is not None and reader.path.is_file()

    def sync_rollout_usage(self) -> None:
        reader = self._ensure_rollout_reader()
        if reader is None:
            return
        point = self.state.checkpoint()
        skip_turns = self.state.live_usage_turns()
        result = reader.read_new(
            point.usage_offset,
            default_model=self.model,
            skip_turns=skip_turns,
        )
        if result is None:
            return
        next_offset, usages = result
        if self.model is None and reader.last_model is not None:
            self.model = reader.last_model
            self.reasoning_effort = reader.last_effort
        if next_offset == point.usage_offset and not usages:
            return
        with self.state.edit() as edit:
            edit.point = replace(edit.point, usage_offset=next_offset)
            edit.payloads.extend(usages)

    def _background_items(self) -> tuple[BridgeBackgroundItem, ...]:
        if self.status == "unavailable":
            return ()
        items: list[BridgeBackgroundItem] = [
            entry[1] for entry in self._open_commands.values() if entry[2]
        ]
        for child in self._subagents.background(self._now()):
            items.append(
                BridgeBackgroundItem(
                    kind=child.kind.value,
                    description=describe(child.description, limit=_COMMAND_LABEL_LIMIT),
                    item_id=child.item_id,
                    started_at=child.started_at,
                    working=True,
                )
            )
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
        self, method: str, turn_id: str, item: dict[str, object], params: dict[str, object]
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
                started_at=self._command_started_at(item, params),
                has_live_background=True,
            ),
            False,
        )

    def _observe_subagent_activity(self, item: dict[str, object]) -> None:
        if item.get("type") != "subAgentActivity":
            return
        agent_thread = as_text(item.get("agentThreadId"))
        kind = as_text(item.get("kind"))
        if not agent_thread or kind not in _FINISHED_SUBAGENT_ACTIVITY:
            return
        self._subagents = self._subagents.learned(
            "thread/status/changed",
            {"threadId": agent_thread, "status": {"type": "idle"}},
            session_id=self.session.thread_id,
            now=self._now(),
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
            self.sync_rollout_usage()
        else:
            self._open_commands.clear()
            self._subagents = SubagentThreads()
        items = self._background_items()
        working: bool | None = None if self.status == "unavailable" else self.status == "running"
        model_pair = (self.model, self.reasoning_effort)
        model_changed = model_pair not in (self._last_model, (None, None))
        with self.state.edit() as edit:
            if self.status == edit.point.status == "unavailable":
                return
            if self.status != edit.point.status or items != self._last_background or model_changed:
                edit.payloads.append(
                    BridgeStatus(
                        status=self.status,
                        working=working,
                        background_items=list(items),
                        model=self.model,
                        reasoning_effort=self.reasoning_effort,
                    )
                )
                edit.point = replace(edit.point, status=self.status)
                self._last_background = items
                self._last_model = model_pair

    async def attach(self) -> None:
        await self._catch_up(await self.session.attach())

    async def subscribe(self) -> None:
        await self._catch_up(await self.session.subscribe())

    async def _catch_up(self, status: ThreadStatus) -> None:
        self._sync_session_metadata()
        await self.read_tail()
        self.sync_rollout_usage()
        # A closed thread runs nothing, even when its last turn never recorded an end.
        running = status == "active" or (status == "idle" and self.active_turn is not None)
        self.set_status(busy=running)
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

    def _drain_children(self) -> None:
        now = self._now()
        for method, params in self.session.drain_child_frames():
            self._subagents = self._subagents.learned(
                method, params, session_id=self.session.thread_id, now=now
            )

    def _apply_parent_frame(self, edit: CodexEdit, method: str, params: dict[str, object]) -> None:
        if method == "turn/started":
            turn_id = DesktopTurn.model_validate(as_object(params.get("turn"))).id
            if edit.turn(turn_id).completed:
                return
        if method in {"thread/settings/updated", "model/rerouted"}:
            self._observe_settings(method, params)
            return
        if method == "thread/tokenUsage/updated":
            if not self._has_readable_rollout():
                project_token_usage(
                    edit,
                    params,
                    thread_id=self.session.thread_id,
                    model=self.model,
                    clock=self.clock,
                )
            return
        project_frame(edit, (method, params), thread_id=self.session.thread_id, clock=self.clock)
        if method in {"item/started", "item/completed"}:
            item = as_object(params.get("item"))
            turn_id = params.get("turnId")
            if isinstance(turn_id, str) and turn_id:
                self._observe_command_item(method, turn_id, item, params)
            if method == "item/completed":
                self._subagents = self._subagents.learned(
                    method, params, session_id=self.session.thread_id, now=self._now()
                )
                self._observe_subagent_activity(item)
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
        self._drain_children()
        frames = self.session.drain()
        if not frames:
            return
        with self.state.edit() as edit:
            for method, params in frames:
                self._apply_parent_frame(edit, method, params)

    def set_status(self, *, busy: bool) -> None:
        self.status = "running" if busy else "idle"
        if not busy:
            self.active_turn = None
