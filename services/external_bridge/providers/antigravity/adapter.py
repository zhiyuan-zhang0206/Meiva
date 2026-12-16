from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from base.lm.harness.antigravity.transcript import ParseState, parse_row
from base.lm.harness.session import (
    AttachedRuntimeAdapter,
    AttachedSessionState,
    AttachedSubagent,
    WakeReceipt,
)
from base.lm.harness.session.transcript import RawRow
from base.lm.harness.session.transcript.entries import Anomaly, AnomalyKind, AnyEntry, Order

from .agy_port import AgyConversationPort, AgySubagentInfo


def _to_attached_subagents(items: Sequence[AgySubagentInfo]) -> tuple[AttachedSubagent, ...]:
    return tuple(
        AttachedSubagent(
            external_id=item.external_id,
            label=item.label,
            status="running" if item.running else "idling",
            started_at=item.started_at,
            last_active_at=item.last_active_at,
            active_workers_count=item.active_workers_count,
        )
        for item in items
    )


def default_antigravity_transcript_path(session_id: str, *, app_data_dir: Path) -> Path:
    return (
        app_data_dir / "brain" / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    )


@dataclass(slots=True)
class AntigravityRuntimeAdapter(AttachedRuntimeAdapter):
    port: AgyConversationPort
    make_uuid: Callable[[], str]

    @property
    def provider(self) -> str:
        return "antigravity"

    async def get_state(self, session_id: str) -> AttachedSessionState:
        state, listed_subagents = await asyncio.gather(
            self.port.get_conversation(session_id),
            self.port.list_subagents(session_id),
        )
        subagents = listed_subagents or state.subagents
        return AttachedSessionState(
            session_id=state.session_id,
            run_state="RUN_STATE_RUNNING" if state.running else "RUN_STATE_IDLE",
            summary=state.summary,
            subagents=_to_attached_subagents(subagents),
        )

    async def bind(self, session_id: str) -> AttachedSessionState:
        state = await self.port.get_conversation(session_id)
        return AttachedSessionState(
            session_id=state.session_id,
            run_state="RUN_STATE_RUNNING" if state.running else "RUN_STATE_IDLE",
            summary=state.summary,
            subagents=_to_attached_subagents(state.subagents),
        )

    async def deliver_wake(
        self,
        session_id: str,
        text: str,
        *,
        client_message_id: str | None = None,
    ) -> WakeReceipt:
        message_id = client_message_id or self.make_uuid()
        await self.port.send_user_message(
            session_id,
            text,
            client_message_id=message_id,
        )
        return WakeReceipt(session_id=session_id, client_message_id=message_id, accepted=True)

    async def interrupt(self, session_id: str) -> bool | None:
        return await self.port.interrupt_conversation(session_id)

    def parse_transcript_rows(
        self, rows: Sequence[RawRow], cursor_state: object
    ) -> tuple[object, tuple[AnyEntry, ...]]:
        parse_state = cursor_state if isinstance(cursor_state, ParseState) else ParseState()
        entries: list[AnyEntry] = []
        for raw_row in rows:
            if raw_row.row is None:
                entries.append(
                    Anomaly(
                        key=f"agy:{raw_row.start}:bad",
                        order=Order(raw_row.start),
                        anomaly=AnomalyKind.BAD_ROW,
                        detail=raw_row.bad or "invalid_row",
                    )
                )
                continue
            parse_state, parsed = parse_row(parse_state, raw_row.row, offset=raw_row.start)
            entries.extend(parsed)
        return parse_state, tuple(entries)
