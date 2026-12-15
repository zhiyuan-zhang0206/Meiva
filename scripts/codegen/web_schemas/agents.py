from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from base.agents.messages.envelope import InboundSender
from base.agents.messages.inbound_images import TimelineUploadFile
from base.agents.messages.quote import Quote
from base.agents.observation.snapshot import AgentSnapshot
from base.api_contracts.agent_contract import AgentStatus
from base.api_contracts.question import QuestionAnswer, QuestionSpec


def _omit_none(value: object) -> bool:
    return value is None


class AgentRow(AgentSnapshot):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "GET /api/agents/{id} detail, including response-required notice bodies.\n"
                "\n"
                "The directory and live roster use bounded cards from base.agents.observation.roster.\n"
                "last_active_at is the real-activity clock; last_inbound_at is the latest\n"
                "inbound message clock."
            )
        }
    )


class AgentVisibilityResult(BaseModel):
    display_to_user: bool
    supported: bool


class AgentMessageEnqueued(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "POST /messages receipt — durable inbound id plus current agent status.\n"
                "\n"
                "Same-key retries return the same `inbound_id`; `status` may be recomputed\n"
                "because the agent can wake while the client reconciles."
            )
        }
    )

    status: AgentStatus
    inbound_id: int | None = None
    duplicate: bool = False


class QuestionItem(BaseModel):
    id: int
    agent_id: int
    agent_label: str | None
    title: str
    content: str | None
    created_at: datetime
    resolved_at: datetime | None = None
    resolution: str | None = None
    reply: str | None = None
    question: QuestionSpec
    answer: QuestionAnswer | None = None
    source_verified_by: str | None = None


class AttentionCounts(BaseModel):
    unread_agents: int
    open_questions: int


class QuestionsFeed(BaseModel):
    awaiting: list[QuestionItem]


class PendingInbound(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "description": (
                "One queued inbound (status='pending', kind='chat') — element of\n"
                "GET /api/agents/{id}/pending.\n"
                "\n"
                "These have not been claimed by the agent yet, so they are absent from\n"
                "the timeline snapshot; the web UI shows them as a compact strip above\n"
                "the composer. `source` disambiguates origin (user / agent:N /\n"
                "watcher:N / ...) so the UI can label who queued it.\n"
                "\n"
                "`images` carries the image reference urls of a multimodal inbound (None\n"
                "when the message has no image) — the same gateway-relative upload urls\n"
                "the timeline renders for a claimed message, so the strip shows\n"
                "thumbnails with one contract."
            )
        },
    )

    id: int
    source: str | None
    sender: InboundSender
    content: str
    images: list[str] | None
    files: list[TimelineUploadFile] | None = None
    quote: Quote | None = None
    created_at: datetime
    browser_send_id: str | None = Field(default=None, exclude_if=_omit_none)


class TokenUsageResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "GET /api/agents/{id}/token-usage response — token usage of the\n"
                "most recent LLM call. `input_tokens` is context-window occupancy.\n"
                "\n"
                "Real-time deltas rely on the SSE `token_usage` event; when\n"
                "switching back to an existing agent, the frontend uses this endpoint\n"
                "to fetch the historical last value to initialize the UI (SSE is\n"
                "fire-and-forget with no persistence). Returns `(0, 0, 0)` if no\n"
                "AIMessage in state.messages carries usage_metadata (new agent /\n"
                "has not run any LLM call yet). `reasoning_tokens` is the\n"
                "reasoning/thinking portion of output (gemini/openai reasoning\n"
                "models + Anthropic thinking); defaults to 0 when absent.\n"
                "\n"
                "`soft_compact_tokens` / `hard_compact_tokens` are the agent model's\n"
                "wind-down-reminder and force-compact thresholds (a fraction of\n"
                "`max_input_tokens`, resolved per agent), so the composer can render the two\n"
                "marks against current occupancy without a second request. Both default to 0\n"
                "when the agent's model has no known context window."
            )
        }
    )

    input_tokens: int
    output_tokens: int
    reasoning_tokens: int = 0
    max_input_tokens: int = 0
    soft_compact_tokens: int = 0
    hard_compact_tokens: int = 0
