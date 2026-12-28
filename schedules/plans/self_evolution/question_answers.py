"""Summarize question card answers from fleet activity inbox text."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type QuestionCategory = Literal[
    "ui_screenshot_preview", "delete_cleanup", "rollout_release_restart", "other"
]

# Match the host's question blocks and the choice reply rendered by answer_reply.
_QUESTION_HEADER = re.compile(
    r'(?:\A|\n\n)Re: question #[0-9]+ "(.+?)"\n\n'
    r"(?=Options:\n|Answer: |Skipped by the user\.)",
    re.DOTALL,
)
_SELECTED_OPTIONS = re.compile(
    r"Options:\n(.+?)\n\nSelected: ([0-9]+(?:, [0-9]+)*)(?:\nComment: ?(.*))?",
    re.DOTALL,
)
_OPTION_NUMBER = re.compile(r"^([0-9]+)\. ", re.MULTILINE)
_RECOMMENDED = re.compile(r"\brecommended\b|" "\u63a8\u8350", re.IGNORECASE)

_PREVIEW = re.compile(
    r"\b(?:screen[ -]?shots?|preview(?:s|ed|ing)?)\b|"
    "\u622a\u56fe|\u9884\u89c8",
    re.IGNORECASE,
)
_CLEANUP = re.compile(
    r"\b(?:delet(?:e[ds]?|ing|ion)|clean[ -]?ups?|clean(?:ing)? up|remov(?:e[ds]?|ing))\b|"
    "\u5220\u9664|\u6e05\u7406",
    re.IGNORECASE,
)
_ROLLOUT = re.compile(
    r"\b(?:roll[ -]?outs?|roll(?:ing)? out|releas(?:e[ds]?|ing)|"
    r"restart(?:s|ed|ing)?|deploy(?:s|ed|ing|ments?)?)\b|"
    "\u4e0a\u7ebf|\u53d1\u5e03|\u53d1\u7248|\u91cd\u542f|\u90e8\u7f72",
    re.IGNORECASE,
)


class QuestionAnswerCounts(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    total_answers: int = Field(ge=0)
    direct_approvals: int = Field(ge=0)
    direct_approval_rate: float | None = Field(ge=0.0, le=1.0)


class QuestionAnswerSummary(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    overall: QuestionAnswerCounts
    by_category: dict[QuestionCategory, QuestionAnswerCounts]


def _category(title: str) -> QuestionCategory:
    # A preview or cleanup for a release belongs to the immediate action.
    if _PREVIEW.search(title):
        return "ui_screenshot_preview"
    if _CLEANUP.search(title):
        return "delete_cleanup"
    if _ROLLOUT.search(title):
        return "rollout_release_restart"
    return "other"


def _is_direct_approval(reply: str) -> bool:
    match = _SELECTED_OPTIONS.fullmatch(reply)
    if match is None:
        return False
    options, selected, comment = match.groups()
    if comment and comment.strip():
        return False
    parts = _OPTION_NUMBER.split(options)
    by_number = dict(zip(parts[1::2], parts[2::2], strict=True))
    return all(_RECOMMENDED.search(by_number.get(number, "")) for number in selected.split(", "))


def _counts(total: int, direct: int) -> QuestionAnswerCounts:
    return QuestionAnswerCounts(
        total_answers=total,
        direct_approvals=direct,
        direct_approval_rate=direct / total if total else None,
    )


def summarize_question_answers(messages: Iterable[str]) -> QuestionAnswerSummary:
    """Count answered cards, with a direct approval requiring only recommended selections."""
    totals: Counter[QuestionCategory] = Counter()
    direct: Counter[QuestionCategory] = Counter()
    for message in messages:
        parts = _QUESTION_HEADER.split(message)
        for title, reply in zip(parts[1::2], parts[2::2], strict=True):
            if reply.strip() == "Skipped by the user.":
                continue
            category = _category(title)
            totals[category] += 1
            if _is_direct_approval(reply):
                direct[category] += 1
    return QuestionAnswerSummary(
        overall=_counts(totals.total(), direct.total()),
        by_category={
            category: _counts(totals[category], direct[category]) for category in sorted(totals)
        },
    )
