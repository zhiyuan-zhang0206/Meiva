from __future__ import annotations

from dataclasses import dataclass, field

from base.lm.harness.antigravity.app_state import AgyConversationState, AgySubagentInfo


@dataclass(frozen=True, slots=True)
class RecordedAgyMessage:
    session_id: str
    text: str
    client_message_id: str


@dataclass(slots=True)
class FakeAgyConversationPort:
    running: bool = False
    summary: str | None = "fake-antigravity"
    step_count: int | None = 0
    subagents: list[AgySubagentInfo] = field(default_factory=list[AgySubagentInfo])
    interrupt_result: bool | None = None
    sent_messages: list[RecordedAgyMessage] = field(default_factory=list[RecordedAgyMessage])
    interrupted_sessions: list[str] = field(default_factory=list[str])

    async def get_conversation(self, session_id: str) -> AgyConversationState:
        return AgyConversationState(
            session_id=session_id,
            running=self.running,
            summary=self.summary,
            step_count=self.step_count,
            subagents=tuple(self.subagents),
        )

    async def list_subagents(self, session_id: str) -> tuple[AgySubagentInfo, ...]:
        del session_id
        return tuple(self.subagents)

    async def send_user_message(
        self, session_id: str, text: str, *, client_message_id: str
    ) -> dict[str, object]:
        self.sent_messages.append(
            RecordedAgyMessage(
                session_id=session_id,
                text=text,
                client_message_id=client_message_id,
            )
        )

        return {}

    async def interrupt_conversation(self, session_id: str) -> bool | None:
        self.interrupted_sessions.append(session_id)
        return self.interrupt_result
