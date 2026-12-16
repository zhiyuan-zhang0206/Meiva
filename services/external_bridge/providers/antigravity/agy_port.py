from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True, slots=True)
class AgySubagentInfo:
    external_id: str
    running: bool
    label: str | None = None
    started_at: str | None = None
    last_active_at: str | None = None
    active_workers_count: int = 0


@dataclass(frozen=True, slots=True)
class AgyConversationState:
    session_id: str
    running: bool
    summary: str | None = None
    step_count: int | None = None
    subagents: tuple[AgySubagentInfo, ...] = ()


@dataclass(frozen=True, slots=True)
class RecordedAgyMessage:
    session_id: str
    text: str
    client_message_id: str


class AgyConversationPort(Protocol):
    async def get_conversation(self, session_id: str) -> AgyConversationState: ...

    async def list_subagents(self, session_id: str) -> tuple[AgySubagentInfo, ...]: ...

    async def send_user_message(
        self, session_id: str, text: str, *, client_message_id: str
    ) -> None: ...

    async def interrupt_conversation(self, session_id: str) -> bool | None: ...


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
