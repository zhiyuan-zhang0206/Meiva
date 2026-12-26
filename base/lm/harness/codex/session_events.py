from __future__ import annotations

from dataclasses import replace

from base.api_contracts.harness.arp.events import (
    AssistantText,
    HarnessCause,
    InterruptConfirmed,
    ModelRerouted,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
    UnsolicitedOutput,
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
from base.lm.harness.codex.frames import JsonObject, RequestParams, as_object, as_text
from base.lm.harness.codex.mapping import item_event, text_delta, token_usage_from
from base.lm.harness.codex.notifications import (
    auth_recovery_from,
    mcp_tool_progress_from,
    model_reroute_from,
    rate_limits_from,
    safety_buffering_from,
)
from base.lm.harness.codex.subagents import SubagentThreads
from base.lm.harness.codex.turns import (
    Inbound,
    NotificationKind,
    TurnRecord,
    binding,
    error_report,
    inbound,
    item,
    settle,
    unclaimed_text,
)
from base.lm.harness.process import tool_snapshot
from base.log import logger


# meiva:note
# Inbound notification routing for CodexSession: buffers frames arriving before
# thread/start or turn/start completes, attributes notifications to the active or
# server-started turn, updates command/subagent/compaction state, and emits ARP events.
# meiva:link base/lm/harness/codex/docs/codex.md
class CodexSessionEvents(BaseHarnessSession[CodexConfig]):
    _transport: AppServerTransport
    _starting: bool
    _opening: OpeningNotifications | None
    _early_notifications: list[tuple[Inbound, JsonObject]]
    _records: dict[str, TurnRecord]
    _interrupting: set[str]
    _commands: OpenCommands
    _subagents: SubagentThreads
    _compact: PendingCompact | None

    def _bind_turn(self, ticket: ActiveTurn, announce: RequestParams, *, starting: bool) -> bool:
        bound = binding(announce, previous=ticket.provider_turn_id, starting=starting)
        if bound is None:
            return False
        if bound.discard:
            # meiva:note
            # A name that changed mid-turn is the provider replaying another turn's
            # transcript: the partial state gathered under the old name is not ours.
            # meiva:link base/lm/harness/docs/attribution.md
            _ = self._records.pop(ticket.turn_id, None)
        ticket.provider_turn_id = bound.name
        ticket.interrupt_ready.set()
        return True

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
        if message is None:
            return
        if self._starting and message.kind not in (
            NotificationKind.TURN_STARTED,
            NotificationKind.RATE_LIMITS,
        ):
            self._buffer_early_notification(message, params)
            return
        self._dispatch_notification(message, params)

    def _buffer_early_notification(self, message: Inbound, params: JsonObject) -> None:
        if not message.turn_id or params.get("threadId") != self._session_id:
            return
        if (
            message.kind is NotificationKind.TEXT_DELTA
            and len(self._early_notifications) >= self.config.max_buffered_events
        ):
            self._dropped_deltas += 1
            return
        self._early_notifications.append((message, params))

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
                self._on_model_rerouted(message, params)
            case NotificationKind.MCP_TOOL_PROGRESS:
                self._on_mcp_tool_progress(message, params)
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
    # The local turn id a provider turn name belongs to: the running ticket's own turn (it may still
    # hold the name only provisionally, see `_bind_turn`), or a turn the server began on its own that
    # `turn/started` made known. A name that is neither is another turn's speech and belongs to no
    # turn here, so a late frame of a turn that already ended never lands on the next one.
    # meiva:link base/lm/harness/docs/delivery.md
    def _attribute(self, name: str | None) -> str | None:
        ticket = self._claim(name)
        if ticket is not None:
            return ticket.turn_id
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

    def _on_item(self, message: Inbound, params: JsonObject) -> None:
        if (pending := self._compact) is not None and pending.owns(message.turn_id):
            completed = message.kind is NotificationKind.ITEM_COMPLETED
            if (event := pending.item(params, completed=completed)) is not None:
                self._emit(event)
                pending.completion.mark_compacted()
            pending.settle()
            return
        phase = "completed" if message.kind is NotificationKind.ITEM_COMPLETED else "started"
        item_payload = as_object(params.get("item"))
        self._commands = self._commands.seen(
            phase,
            message.turn_id,
            item_payload,
            started_at=started_at_seconds(item_payload, params),
            now=self._clock.now().timestamp(),
        )
        local = self._attribute(message.turn_id)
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

    def _on_model_rerouted(self, message: Inbound, params: JsonObject) -> None:
        reroute = model_reroute_from(params)
        if reroute is None:
            return
        self._model = reroute.to_model
        local = self._attribute(message.turn_id)
        logger.warning(
            "Codex model rerouted: {} -> {} (reason={})",
            reroute.from_model or "unknown",
            reroute.to_model,
            reroute.reason or "unknown",
            agent_id=self.agent_id,
            harness="codex",
        )
        self._emit(
            ModelRerouted(
                from_model=reroute.from_model,
                to_model=reroute.to_model,
                reason=reroute.reason,
                turn_id=local,
                session_id=self._session_id,
            )
        )

    def _on_mcp_tool_progress(self, message: Inbound, params: JsonObject) -> None:
        local = self._attribute(message.turn_id)
        if local is None:
            return
        progress = mcp_tool_progress_from(params, turn_id=local)
        if progress is not None:
            self._emit(progress)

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

    # meiva:note
    # An error the server will not retry, on a turn this session is not running, is
    # news about the provider rather than a verdict on our turn. It reaches the sink
    # instead of ending a wait it has nothing to do with.
    # meiva:link base/lm/harness/docs/attribution.md
    def _on_error(self, params: JsonObject) -> None:
        report = error_report(params)
        if report is None:
            return
        if (pending := self._compact) is not None and pending.owns(report.turn_id):
            pending.fail(f"Codex compaction failed: {report.text}")
            return
        local = self._attribute(report.turn_id)
        if local is None:
            self._unsolicited(UnsolicitedOutput(source="error", text=report.text))
            return
        if report.code != "usageLimitExceeded":
            self._emit(TurnFaulted(turn_id=local, error=report.text))

    # meiva:note
    # `turn/started` names the turn the server is about to run, and it can arrive
    # before `turn/start` has answered. Only a turn this session is in the middle
    # of starting may provisionally take the name so interruption can target it. A turn
    # that starts while this session has none of its own running is the server's: a
    # background wake-up, a queued message. It is observed as a turn of its own, so its
    # text and tools are attributed to it and the next turn we submit waits for it.
    # meiva:link base/lm/harness/docs/delivery.md
    def _on_turn_started(self, params: JsonObject) -> None:
        if (pending := self._compact) is not None and pending.start(observed_turn_name(params)):
            return
        ticket = self._active
        if ticket is not None:
            _ = self._bind_turn(ticket, params, starting=self._starting)
            return
        name = observed_turn_name(params)
        if name is None or name in self._ledger.open_turns or self._closed:
            return
        local = self._mint_turn_id()
        self._ledger = self._ledger.bind_turn(name, local)
        self._observed.add(local)
        self._baseline = tool_snapshot(self._probe, self._transport.pid)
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
        ticket = self._claim(name)
        local = ticket.turn_id if ticket is not None else self._ledger.local_turn(name)
        if local is None:
            # meiva:note
            # A completion for a turn this session did not run: a turn an earlier session ran and
            # the served transcript replays, or work the server did without announcing it. It is
            # neither our boundary nor a failure, and its reply is content the agent has not
            # read — so it goes to the sink the way any other inbound does.
            # meiva:link base/lm/harness/docs/attribution.md
            self._unsolicited(
                UnsolicitedOutput(source="turn/completed", text=unclaimed_text(message.turn))
            )
            return
        provider_name = name or ""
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
        self._totals = settlement.totals
        self._interrupting.discard(provider_name)
        completed = replace(settlement.completed, generation=self.generation)
        self._emit(completed)
        if completed.interrupted:
            self._emit(InterruptConfirmed(local, self.generation))
        if ticket is not None:
            self._complete(ticket)
        else:
            self._observed.discard(local)

    def _turn_record(self, turn_id: str) -> TurnRecord:
        return self._records.get(turn_id) or TurnRecord()
