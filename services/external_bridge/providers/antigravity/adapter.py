from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from base.lm.harness.antigravity.app_state import AgyConversationPort, AgySubagentInfo
from base.lm.harness.antigravity.transcript import ParseState, parse_rows
from base.lm.harness.session import (
    AttachedRuntimeAdapter,
    AttachedSessionState,
    AttachedSubagent,
    WakeReceipt,
)
from base.lm.harness.session.transcript import RawRow
from base.lm.harness.session.transcript.entries import AnyEntry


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


@dataclass(slots=True)
class AntigravityRuntimeAdapter(AttachedRuntimeAdapter):
    port: AgyConversationPort
    make_uuid: Callable[[], str]

    @property
    def provider(self) -> str:
        return "antigravity"

    async def get_state(self, session_id: str) -> AttachedSessionState:
        state, listed_subagents = await asyncio.gather(
            self.bind(session_id),
            self.port.list_subagents(session_id),
        )
        if not listed_subagents:
            return state
        return replace(state, subagents=_to_attached_subagents(listed_subagents))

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
        result = await self.port.send_user_message(
            session_id,
            text,
            client_message_id=message_id,
        )
        return WakeReceipt(session_id=session_id, client_message_id=message_id, rpc_result=result)

    async def interrupt(self, session_id: str) -> bool | None:
        return await self.port.interrupt_conversation(session_id)

    def parse_transcript_rows(
        self, rows: Sequence[RawRow], cursor_state: object
    ) -> tuple[object, tuple[AnyEntry, ...]]:
        parse_state = cursor_state if isinstance(cursor_state, ParseState) else ParseState()
        return parse_rows(parse_state, rows)
