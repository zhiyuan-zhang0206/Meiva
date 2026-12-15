from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True, slots=True)
class AgyConversationState:
    session_id: str
    running: bool
    summary: str | None = None
    step_count: int | None = None


@dataclass(frozen=True, slots=True)
class RecordedAgyMessage:
    session_id: str
    text: str
    client_message_id: str


class AgyConversationPort(Protocol):
    async def get_conversation(self, session_id: str) -> AgyConversationState: ...

    async def send_user_message(
        self, session_id: str, text: str, *, client_message_id: str
    ) -> None: ...

    async def interrupt_conversation(self, session_id: str) -> bool | None: ...


@dataclass(slots=True)
class FakeAgyConversationPort:
    running: bool = False
    summary: str | None = "fake-antigravity"
    step_count: int | None = 0
    interrupt_result: bool | None = None
    sent_messages: list[RecordedAgyMessage] = field(default_factory=list[RecordedAgyMessage])
    interrupted_sessions: list[str] = field(default_factory=list[str])

    async def get_conversation(self, session_id: str) -> AgyConversationState:
        return AgyConversationState(
            session_id=session_id,
            running=self.running,
            summary=self.summary,
            step_count=self.step_count,
        )

    async def send_user_message(
        self, session_id: str, text: str, *, client_message_id: str
    ) -> None:
        self.sent_messages.append(
            RecordedAgyMessage(
                session_id=session_id,
                text=text,
                client_message_id=client_message_id,
            )
        )

    async def interrupt_conversation(self, session_id: str) -> bool | None:
        self.interrupted_sessions.append(session_id)
        return self.interrupt_result
