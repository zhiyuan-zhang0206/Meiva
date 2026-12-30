from __future__ import annotations

from dataclasses import replace

from base.api_contracts.harness.arp.events import (
    AckSignal,
    AssistantText,
    HarnessCause,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.base_session import ActiveTurn, BaseHarnessSession
from base.lm.harness.codex.app_server.admission import observed_turn_name
from base.lm.harness.codex.app_server.commands import OpenCommands, started_at_seconds
from base.lm.harness.codex.app_server.config import CodexConfig
from base.lm.harness.codex.app_server.operations import PendingCompact
from base.lm.harness.codex.app_server.transport import (
    AppServerTransport,
    OpeningNotifications,
)
from base.lm.harness.codex.frames import JsonObject, as_object, as_text
from base.lm.harness.codex.mapping import item_event, text_delta, token_usage_from
from base.lm.harness.codex.notifications import (
    auth_recovery_from,
    model_reroute_from,
    rate_limits_from,
    safety_buffering_from,
)
from base.lm.harness.codex.subagents import SubagentThreads
from base.lm.harness.codex.turns import (
    Inbound,
    NotificationKind,
    TurnRecord,
    error_report,
    inbound,
    item,
    settle,
    user_message_key,
)
from base.lm.harness.process import tool_snapshot
from base.log import logger


# meiva:note
# App-server notifications route by native identity. Only a thread opening or an
# unbound turn launch needs attribution evidence from a later frame.
# meiva:link base/lm/harness/codex/docs/codex.md
class CodexSessionEvents(BaseHarnessSession[CodexConfig]):
    _transport: AppServerTransport
    _opening: OpeningNotifications | None
    _launch_frames: list[tuple[Inbound, JsonObject]] | None
    _ended_turn_names: set[str]
    _turn_baselines: dict[str, dict[int, str]]
    _records: dict[str, TurnRecord]
    _interrupting: set[str]
    _commands: OpenCommands
    _subagents: SubagentThreads
    _compact: PendingCompact | None

    def _accept_start(self, ticket: ActiveTurn, name: str) -> None:
        ticket.provider_turn_id = name
        key = ticket.input_key
        self._ledger = self._ledger.bind_turn(name, ticket.turn_id).scoped(key, name)
        ticket.interrupt_ready.set()
        self._emit(
            TurnStarted(
                ticket.turn_id, TurnOrigin.INPUT, (key,), self.generation, provider_turn_id=name
            )
        )
        self._apply(self._ledger.received(key, AckSignal.STRONG))
        if self._launch_frames is not None:
            for message, params in self._launch_frames:
                if message.turn_id == name:
                    self._dispatch_notification(message, params)
            self._launch_frames.clear()

    def _on_notification(self, method: str, params: JsonObject) -> None:
        if self._opening is not None and as_text(params.get("threadId")) is not None:
            self._opening.append(method, params)
            return
        now = self._clock.now().timestamp()
        held = self._subagents.background(now)
        self._subagents = self._subagents.learned(
            method, params, session_id=self._session_id, now=now
        )
        # A sub-agent's frame can change the list without being a notification of this session.
        if self._subagents.background(now) != held:
            self.on_change()
        message = inbound(method, params, session_id=self._session_id)
        if message is not None and not self._stage_launch_frame(message, params):
            self._dispatch_notification(message, params)

    def _stage_launch_frame(self, message: Inbound, params: JsonObject) -> bool:
        """Keep only frames that still need evidence linking a native turn to the input."""
        frames = self._launch_frames
        ticket = self._active
        name = message.turn_id
        if (
            frames is None
            or ticket is None
            or not name
            or self._ledger.local_turn(name) is not None
            or name in self._ended_turn_names
            or self._ledger.scope_of(ticket.input_key) is not None
        ):
            return False
        if not message.explicit_parent_scope:
            return True
        payload = as_object(params.get("item"))
        if (
            as_text(payload.get("id"))
            and user_message_key(message.kind, payload) == ticket.input_key
        ):
            self._accept_start(ticket, name)
            return False
        if (
            message.kind is NotificationKind.TEXT_DELTA
            and len(frames) >= self.config.max_buffered_events
        ):
            self._dropped_deltas += 1
        else:
            frames.append((message, params))
        return True

    def _dispatch_notification(self, message: Inbound, params: JsonObject) -> None:
        # A text delta only adds text; everything else may change what the session holds.
        if message.kind is not NotificationKind.TEXT_DELTA:
            self.on_change()
        match message.kind:
            case NotificationKind.TEXT_DELTA:
                self._on_text_delta(message, params)
            case NotificationKind.ITEM_STARTED | NotificationKind.ITEM_COMPLETED:
                self._on_item(message, params)
            case NotificationKind.USAGE:
                self._on_usage(message, params)
            case NotificationKind.RATE_LIMITS:
                self._on_rate_limits(params)
            case NotificationKind.MODEL_REROUTED:
                self._on_model_rerouted(params)
            case NotificationKind.SAFETY_BUFFERING:
                self._on_safety_buffering(params)
            case NotificationKind.AUTH_RECOVERY_STARTED | NotificationKind.AUTH_RECOVERY_COMPLETED:
                self._on_auth_recovery(message.kind, params)
            case NotificationKind.TURN_STARTED:
                self._on_turn_started(params)
            case NotificationKind.TURN_COMPLETED:
                self._on_turn_completed(message)
            case NotificationKind.ERROR:
                self._on_error(params)

    # meiva:note
    # An unnamed frame can use a confirmed input turn for ordinary telemetry.
    # An explicit native ID must resolve on its own.
    # meiva:link base/lm/harness/docs/delivery.md
    def _attribute(self, name: str | None) -> str | None:
        if name is None and self._active is not None:
            name = self._ledger.scope_of(self._active.input_key)
        return self._ledger.local_turn(name)

    def _on_text_delta(self, message: Inbound, params: JsonObject) -> None:
        local = self._attribute(message.turn_id)
        if local is None:
            return
        record = self._turn_record(local)
        direct = message.explicit_parent_scope and self._claim(message.turn_id) is not None
        reply = direct and as_text(params.get("itemId")) in record.reply_blocks
        for event in text_delta(params, turn_id=local, reply=reply):
            self._emit(event)

    def _on_compaction_item(self, message: Inbound, params: JsonObject) -> bool:
        pending = self._compact
        if pending is None or not pending.owns(message.turn_id):
            return False
        completed = message.kind is NotificationKind.ITEM_COMPLETED
        if (event := pending.item(params, completed=completed)) is not None:
            self._emit(event)
            pending.completion.mark_compacted()
        pending.settle()
        return True

    def _on_item(self, message: Inbound, params: JsonObject) -> None:
        if self._on_compaction_item(message, params):
            return
        phase = "completed" if message.kind is NotificationKind.ITEM_COMPLETED else "started"
        item_payload = as_object(params.get("item"))
        local = self._attribute(message.turn_id)
        if local is not None or phase == "completed":
            self._commands = self._commands.seen(
                phase,
                message.turn_id,
                item_payload,
                started_at=started_at_seconds(item_payload, params),
                now=self._clock.now().timestamp(),
            )
        if local is None:
            return
        if message.explicit_parent_scope and self._claim(message.turn_id) is not None:
            self._records[local] = self._turn_record(local).with_reply_item(message.kind, params)
        step = item(message.kind, params)
        if step.user_message_key is not None and params.get("threadId") == self._session_id:
            self._apply(self._ledger.in_context(step.user_message_key, local))
        if step.text is not None:
            record = self._turn_record(local).with_text(step.text, final=step.final)
            self._records[local] = record
            block = as_text(as_object(params.get("item")).get("id")) or None
            self._emit(AssistantText(local, step.text, block=block))
        for event in item_event(params, phase=step.phase, turn_id=local):
            self._emit(event)

    def _on_usage(self, message: Inbound, params: JsonObject) -> None:
        local = self._attribute(message.turn_id)
        if local is None:
            return
        reading = token_usage_from(params, turn_id=local)
        self._records[local] = self._turn_record(local).with_usage(reading.usage)
        if reading.context is not None:
            self._emit(replace(reading.context, generation=self.generation))

    def _on_rate_limits(self, params: JsonObject) -> None:
        for event in rate_limits_from(params, session_id=self._session_id):
            self._emit(event)

    def _on_model_rerouted(self, params: JsonObject) -> None:
        reroute = model_reroute_from(params)
        if reroute is None:
            return
        self._model = reroute.to_model
        logger.warning(
            "Codex model rerouted: {} -> {} (reason={})",
            reroute.from_model or "unknown",
            reroute.to_model,
            reroute.reason or "unknown",
            agent_id=self.agent_id,
            harness="codex",
        )

    def _on_safety_buffering(self, params: JsonObject) -> None:
        buffering = safety_buffering_from(params)
        log = logger.warning if buffering.show_buffering_ui else logger.info
        log(
            "Codex safety buffering updated (model={}, show_ui={}, faster_model={}, reasons={}, use_cases={})",
            buffering.model or "unknown",
            buffering.show_buffering_ui,
            buffering.faster_model or "none",
            ",".join(buffering.reasons) or "none",
            ",".join(buffering.use_cases) or "none",
            agent_id=self.agent_id,
            harness="codex",
        )

    def _on_auth_recovery(self, kind: NotificationKind, params: JsonObject) -> None:
        recovery = auth_recovery_from(params)
        if kind is NotificationKind.AUTH_RECOVERY_STARTED:
            logger.warning(
                "Codex auth recovery started (provider={}): {}",
                recovery.provider or "unknown",
                recovery.message or "",
                agent_id=self.agent_id,
                harness="codex",
            )
        else:
            logger.info(
                "Codex auth recovery completed (provider={}): {}",
                recovery.provider or "unknown",
                recovery.message or "",
                agent_id=self.agent_id,
                harness="codex",
            )

    def _on_error(self, params: JsonObject) -> None:
        report = error_report(params)
        if report is None:
            return
        if (pending := self._compact) is not None and pending.owns(report.turn_id):
            pending.fail(f"Codex compaction failed: {report.text}")
            return
        local = self._attribute(report.turn_id)
        if local is not None and report.code != "usageLimitExceeded":
            self._emit(TurnFaulted(turn_id=local, error=report.text))

    # meiva:note
    # A start notification alone does not identify a pending input: app-server
    # may replay another turn. Use it as an interrupt target until input evidence arrives.
    # meiva:link base/lm/harness/docs/delivery.md
    def _on_turn_started(self, params: JsonObject) -> None:
        name = observed_turn_name(params)
        if (
            name is None
            or params.get("threadId") != self._session_id
            or name in self._ledger.open_turns
            or name in self._ended_turn_names
            or self._closed
        ):
            return
        if (pending := self._compact) is not None and pending.start(name):
            return
        ticket = self._active
        if (
            self._launch_frames is not None
            and ticket is not None
            and self._ledger.scope_of(ticket.input_key) is None
        ):
            ticket.provider_turn_id = name
            ticket.interrupt_ready.set()
            return
        local = self._mint_turn_id()
        self._ledger = self._ledger.bind_turn(name, local)
        self._observed.add(local)
        self._turn_baselines[local] = tool_snapshot(self._probe, self._transport.pid)
        self._emit(
            TurnStarted(
                local,
                TurnOrigin.HARNESS,
                (),
                self.generation,
                cause=HarnessCause.UNKNOWN,
                detail="turn/started",
                provider_turn_id=name,
            )
        )

    def _on_turn_completed(self, message: Inbound) -> None:
        name = message.turn_id
        if (pending := self._compact) is not None and pending.owns(name):
            self._compact = None
            pending.complete(message.turn)
            return
        survived = message.turn.get("status") == "completed"
        self._commands = self._commands.turn_ended(name, survived=survived)
        local = self._ledger.local_turn(name)
        if name is None or local is None:
            return
        ticket = self._claim(name)
        provider_name = name
        self._apply(self._ledger.lose_unsettled(provider_name))
        self._ledger, first = self._ledger.end_turn(provider_name)
        if first is None:
            return
        settlement = settle(
            turn_id=local,
            session_id=self._session_id,
            turn=message.turn,
            record=self._turn_record(local),
            totals=self._totals,
        )
        _ = self._records.pop(local, None)
        _ = self._turn_baselines.pop(local, None)
        self._ended_turn_names.add(provider_name)
        self._totals = settlement.totals
        self._interrupting.discard(provider_name)
        self._emit(replace(settlement.completed, generation=self.generation))
        if ticket is not None:
            self._complete(ticket)
        else:
            self._observed.discard(local)

    def _turn_record(self, turn_id: str) -> TurnRecord:
        return self._records.get(turn_id) or TurnRecord()
