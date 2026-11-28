from __future__ import annotations

from pydantic import Field

from base.config.base import EnvSettings


class AgentSkillRecallSettings(EnvSettings):
    skill_recall_enabled: bool = Field(
        title="Suggest relevant skills before a turn",
        default=True,
        alias="MEIVA_SKILL_RECALL",
        description=(
            "Before each turn woken by a message from a person or by a schedule, score every "
            "skill in the agent's index against the recent conversation and name the best "
            "matches in a system note, so a relevant playbook is offered without the agent "
            "having to match its index by hand. A skill the agent already read, was already "
            "offered, or has preloaded is not offered again until the context is compacted. "
            "Off makes no model call."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_model: str = Field(
        title="Skill suggestion decision model",
        default="liquid-d1.2-ultra",
        alias="MEIVA_SKILL_RECALL_MODEL",
        description=(
            "Decision model that scores the skill index for skill recall: one yes/no question "
            "per skill against the shared conversation state, split into parallel batches of "
            "at most the model's `max_questions` when the catalog exceeds a single request cap "
            "(128 on Liquid AI). Must be a decision model (not a chat model). Default switched "
            "to liquid-d1.2-ultra on 2026-11-29 after live verification of parallel batching, "
            "recall-first thresholds, and peer-gate separation; recalibrate thresholds before "
            "changing the model or prompt wording."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_threshold: float = Field(
        title="Minimum relevance for skill suggestions",
        default=0.30,
        gt=0,
        le=1,
        alias="MEIVA_SKILL_RECALL_THRESHOLD",
        description=(
            "Lowest probability of 'yes' at which a skill is offered on person- or "
            "schedule-woken turns. Lowered to 0.30 (2026-11-29) for recall-first coverage and "
            "live-verified on liquid-d1.2-ultra: an extra one-line suggestion costs ~35 tokens "
            "and can be ignored, whereas missing an applicable workflow, goal, or verification "
            "skill causes rework."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_peer_threshold: float = Field(
        title="Minimum relevance for peer-message skill suggestions",
        default=0.30,
        gt=0,
        le=1,
        alias="MEIVA_SKILL_RECALL_PEER_THRESHOLD",
        description=(
            "Lowest probability of 'yes' at which a skill is offered on a turn woken by "
            "another agent's message, instead of skill_recall_threshold. Lowered to 0.30 "
            "(2026-11-29) to match person/schedule turns under recall-first coverage "
            "(re-thresholding the historical 999-message peer_recall_replay.json score fixture "
            "from 0.70 to 0.30 raises coverage across its 428 work dispatches from 63.3% to "
            "100.0%). Only used when skill_recall_peer_messages is on."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_max: int = Field(
        title="Maximum suggested skills per turn",
        default=8,
        ge=0,
        alias="MEIVA_SKILL_RECALL_MAX",
        description=(
            "The most skills one recall note offers. Raised to 8 (2026-11-29) so domain "
            "implementation skills and tie-breaking do not crowd out general workflow, "
            "goal-contract, or verification skills under recall-first scoring, while bounding "
            "prompt overhead to at most eight summary lines (~280 tokens). Ties on the score "
            "are broken by skill identifier, so the choice is deterministic. 0 offers nothing."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_deadline_seconds: float = Field(
        title="Skill suggestion timeout (seconds)",
        default=6.0,
        gt=0,
        alias="MEIVA_SKILL_RECALL_DEADLINE_SECONDS",
        description=(
            "Wall-clock budget (seconds) for one skill-recall pass. Recall runs before the LLM "
            "on every person- or schedule-woken turn, so a slow decision provider must not hold "
            "the turn: when the deadline expires the turn proceeds with no skill note and the "
            "next one tries again. Independent of memory_recall_deadline_seconds. Set to 6.0 "
            "(2026-11-18) when the default skill_recall_model was gemini-decision-1, which had "
            "a long tail: its completed recall calls over 24h (n=471) all finished under the "
            "old 3.0s cut (max 2.98s, i.e. the slower ones were cut off), and its memory-rerank "
            "calls on the same model (n=1722) ran p95 3.1s / p99 7.7s, with 5.6% over 3s and "
            "2.2% over 6s. 6.0s keeps the bound on the turn's first LLM call while leaving "
            "headroom for parallel skill-recall batches."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_peer_messages: bool = Field(
        title="Suggest skills for peer messages",
        default=True,
        alias="MEIVA_SKILL_RECALL_PEER_MESSAGES",
        description=(
            "Also consider turns woken by another agent's message, not only by a person or a "
            "schedule. A peer message is scored only when the peer gate passes: one cheap "
            "decision request checks whether the message asks for concrete work rather than "
            "reporting status or acknowledging receipt. Off keeps the 2026-10-11 behaviour "
            "exactly; the peer gate exists because most inbound messages are peer traffic."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_peer_gate_work_floor: float = Field(
        title="Peer message work request threshold",
        default=0.15,
        gt=0,
        le=1,
        alias="MEIVA_SKILL_RECALL_PEER_GATE_WORK_FLOOR",
        description=(
            "Peer gate: skip a peer message only when the probability that it asks the "
            "recipient to do work is at or below this floor, i.e. when it is very clearly a "
            "pure status report, acknowledgement or casual chat. Lowered to 0.15 (2026-11-29) "
            "for recall-first coverage: any peer message with even slight work likelihood "
            "passes and is scored rather than dropped, because a missed offer costs a redo "
            "while an extra offer costs one line in the prompt."
        ),
        json_schema_extra={
            "help_text": "Skip messages whose probability of requesting work is at or below this threshold.",
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_peer_gate_max_chars: int = Field(
        title="Peer message screening limit (characters)",
        default=4000,
        gt=0,
        alias="MEIVA_SKILL_RECALL_PEER_GATE_MAX_CHARS",
        description=(
            "Peer gate: only the first this-many characters of the peer message are sent to the "
            "decision model. The gate reads one message, never the conversation, which is what "
            "makes it about 15x cheaper than the recall pass it guards on typical messages "
            "(about 3x at this cap)."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    skill_recall_peer_gate_deadline_seconds: float = Field(
        title="Peer message screening timeout (seconds)",
        default=6.0,
        gt=0,
        alias="MEIVA_SKILL_RECALL_PEER_GATE_DEADLINE_SECONDS",
        description=(
            "Timeout (seconds) of the peer gate's one decision request, applied both by the HTTP "
            "client and by the gate's wall-clock wait; a timeout or provider error fails open and "
            "proceeds to skill recall for that turn rather than silently dropping skills. "
            "Set to 6.0 (2026-11-18): at 3.0s, 178 of 819 "
            "gate attempts in 24h (21.7%, every machine between 17% and 26%) ended in a "
            "ReadTimeout or ConnectTimeout on gemini-decision-1, although the completed calls "
            "ran p95 1.67s; the misses were the model's tail (its memory-rerank calls run p99 "
            "7.7s). Matched to skill_recall_deadline_seconds, the same model's budget for the "
            "recall pass the gate guards."
        ),
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
            "per_agent": True,
            "lifecycle": "live",
        },
    )
