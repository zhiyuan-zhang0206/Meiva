from __future__ import annotations

import json
from datetime import datetime
from typing import get_args

from base.api_contracts.conversation.live_chat import (
    MAX_LIVE_DRAFT_ROWS,
    MAX_LIVE_TEXT_BYTES,
    ConversationDraft,
    DraftBlock,
    DraftWork,
    DraftWorkKind,
)

from .delivery_session import LiveTurn

_TRUNCATED = "\n[Truncated]"


def _text_bytes(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode()) - 2


def _bounded_text(text: str, budget: int) -> str:
    if _text_bytes(text) <= budget:
        return text
    remaining = budget - _text_bytes(_TRUNCATED)
    if remaining < 0:
        return ""
    low, high = 0, min(len(text), remaining)
    while low < high:
        middle = (low + high + 1) // 2
        if _text_bytes(text[:middle]) <= remaining:
            low = middle
        else:
            high = middle - 1
    return text[:low] + _TRUNCATED


def append_visible_text(active: LiveTurn, block: str, text: str) -> bool:
    if block in active.truncated_blocks or (
        block not in active.visible_text and len(active.visible_text) >= MAX_LIVE_DRAFT_ROWS
    ):
        return False
    previous = active.visible_text.get(block, "")
    used = active.visible_bytes - _text_bytes(previous)
    candidate = previous + text.encode(errors="replace").decode()
    current = _bounded_text(candidate, MAX_LIVE_TEXT_BYTES - used)
    if current != candidate:
        active.truncated_blocks.add(block)
    if current == previous:
        return False
    active.visible_text[block] = current
    active.visible_bytes = used + _text_bytes(current)
    return True


def read_draft(active: LiveTurn) -> ConversationDraft:
    budget = MAX_LIVE_TEXT_BYTES - active.visible_bytes
    blocks = tuple(
        DraftBlock(id=block, text=text) for block, text in active.visible_text.items() if text
    )
    work: list[DraftWork] = []
    for item in list(active.work.values())[-MAX_LIVE_DRAFT_ROWS:]:
        if item.item_id in active.visible_text or item.kind not in get_args(DraftWorkKind):
            continue
        text = _bounded_text(item.payload.encode(errors="replace").decode(), budget)
        budget -= _text_bytes(text)
        if text:
            work.append(
                DraftWork(
                    id=item.item_id,
                    kind=item.kind,  # pyright: ignore[reportArgumentType]
                    text=text,
                    started_at=None
                    if item.started_at is None
                    else datetime.fromisoformat(item.started_at),
                    ended_at=None
                    if item.ended_at is None
                    else datetime.fromisoformat(item.ended_at),
                )
            )
    return ConversationDraft(turn=active.selection, blocks=blocks, work=tuple(work))
