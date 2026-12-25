"""Parity tests verifying Python visibility classification against the shared fixture."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, TypedDict

from pydantic import TypeAdapter

from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.values import TimelineItem
from meiva_meta_harness.domain.timeline.visibility import (
    evaluate_assistant_visibility,
    evaluate_item_visibility,
)

_FIXTURE = (
    Path(__file__).resolve().parents[4]
    / "base/api_contracts/tests/fixtures/timeline_visibility_cases.json"
)


class _ParityCase(TypedDict):
    name: str
    kind: Literal[
        "user_message",
        "assistant_message",
        "reasoning",
        "tool_call",
        "tool_call_output",
        "system_note",
    ]
    payload: str
    reply_mode: Literal["naive", "prefix", "bridge"] | None
    non_human_wake: bool
    explicit_visibility: bool
    source: str | None
    expected_display: str
    expected_user_facing: bool


_PARITY_CASES = TypeAdapter(list[_ParityCase])


def test_python_matches_shared_timeline_visibility_fixture() -> None:
    cases = _PARITY_CASES.validate_json(_FIXTURE.read_text(encoding="utf-8"))
    assert len(cases) >= 20
    for idx, case in enumerate(cases, start=1):
        item_v4 = TimelineItemV4(
            seq=str(idx),
            rev=str(idx),
            item_id=f"case:{idx}",
            kind=TimelineItemKind(case["kind"]),
            status=TimelineItemStatus.COMPLETED,
            source=case["source"],
            payload=case["payload"],
            meta=TimelineItemMeta(
                reply_mode=case["reply_mode"],
                non_human_wake=case["non_human_wake"],
                explicit_visibility=case["explicit_visibility"],
            ),
        )
        vis_v4 = evaluate_assistant_visibility(item_v4)
        assert (vis_v4.display_text, vis_v4.user_facing) == (
            case["expected_display"],
            case["expected_user_facing"],
        ), case["name"]

        item_t = TimelineItem(
            item_id=f"case:{idx}",
            kind=case["kind"],
            source=case["source"],
            payload=case["payload"],
            reply_mode=case["reply_mode"],
            non_human_wake=case["non_human_wake"],
            explicit_visibility=case["explicit_visibility"],
        )
        vis_t = evaluate_item_visibility(item_t)
        assert (vis_t.display_text, vis_t.user_facing) == (
            case["expected_display"],
            case["expected_user_facing"],
        ), case["name"]
