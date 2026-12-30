"""Summarize bare approvals after inline confirmation prompts."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field

# Match the entire answer so a leading acknowledgement cannot hide additional instructions.
_APPROVAL = re.compile(
    r"(?:yes|ok(?:ay)?|sure)(?:[, ]+please)?"
    r"|approved|go ahead|please (?:go ahead|proceed)|proceed|do it|do (?:them )?all|sounds good"
    # Common Chinese acknowledgements and short instructions to proceed.
    r"|\u597d(?:\u7684|\u5440|\u554a|\u5427)?"
    r"|\u884c(?:\u7684|\u5440|\u554a|\u5427)?"
    r"|\u53ef\u4ee5(?:\u7684|\u5440|\u554a)?"
    r"|\u540c\u610f|\u6279\u51c6|\u786e\u8ba4|\u6ca1\u95ee\u9898"
    r"|\u597d[, ]*\u53ef\u4ee5"
    r"|(?:\u597d[, ]*)?(?:\u8bd5\u8bd5\u770b|\u8bd5\u8bd5\u5427|\u76f4\u63a5(?:\u8dd1|\u505a|\u5f00\u8dd1|\u5f00\u59cb))"
    r"|(?:\u5168\u90e8|\u5168|\u90fd|\u4e00\u8d77)\u90fd?\u505a(?:\u5440|\u5427|\u554a)?",
    re.IGNORECASE,
)
_AUDIT_SAMPLE_LIMIT = 20


class InlineApprovalCounts(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    user_messages_after_questions: int = Field(ge=0)
    short_approvals: int = Field(ge=0)
    short_approval_rate: float | None = Field(ge=0.0, le=1.0)


class InlineApprovalAgent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    host: str
    agent: str
    alias: int | None
    label: str | None
    counts: InlineApprovalCounts


class InlineApprovalPointer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    host: str
    agent: str
    alias: int | None
    label: str | None
    inbox_id: int


class InlineApprovalSummary(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    overall: InlineApprovalCounts
    by_agent: tuple[InlineApprovalAgent, ...]
    samples: tuple[InlineApprovalPointer, ...]


def _counts(total: int, approvals: int) -> InlineApprovalCounts:
    return InlineApprovalCounts(
        user_messages_after_questions=total,
        short_approvals=approvals,
        short_approval_rate=approvals / total if total else None,
    )


def summarize_inline_approvals(
    replies: Iterable[tuple[InlineApprovalPointer, str]],
) -> InlineApprovalSummary:
    """Count replies in the planner's stable batch order and sample the first bare approvals."""
    totals: Counter[tuple[str, str]] = Counter()
    approvals: Counter[tuple[str, str]] = Counter()
    agents: dict[tuple[str, str], InlineApprovalPointer] = {}
    samples: list[InlineApprovalPointer] = []
    for pointer, text in replies:
        key = (pointer.host, pointer.agent)
        agents[key] = pointer
        totals[key] += 1
        answer = normalize("NFKC", text).strip().rstrip("\u3002.!").rstrip()
        if _APPROVAL.fullmatch(answer):
            approvals[key] += 1
            if len(samples) < _AUDIT_SAMPLE_LIMIT:
                samples.append(pointer)
    return InlineApprovalSummary(
        overall=_counts(totals.total(), approvals.total()),
        by_agent=tuple(
            InlineApprovalAgent(
                host=host,
                agent=agent,
                alias=pointer.alias,
                label=pointer.label,
                counts=_counts(totals[host, agent], approvals[host, agent]),
            )
            for (host, agent), pointer in sorted(agents.items())
        ),
        samples=tuple(samples),
    )
