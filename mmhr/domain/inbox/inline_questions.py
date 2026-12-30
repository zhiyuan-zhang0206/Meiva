"""Find inline confirmation prompts in an agent's visible timeline."""

from __future__ import annotations

import re
from bisect import bisect_right
from datetime import UTC, datetime
from sqlite3 import Connection
from unicodedata import normalize

from pydantic import TypeAdapter

from base.agents.messages.reply_intent import (
    evaluate_assistant_payload_visibility,
    parse_reply_visibility,
)
from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemMeta
from base.host.boundary.untyped import object_of

_PROMPT = re.compile(
    # Chinese offer, preference, and authorization questions.
    r"(?:\u8981\u4e0d\u8981|\u8981\u6211|\u9700\u8981\u6211"
    r"|\u4f60(?:\u60f3|\u504f\u5411|\u503e\u5411|\u5e0c\u671b)|\u53ef\u4ee5\u5417|\u6ee1\u610f\u5417"
    r"|\u662f\u5426(?:\u8981|\u76f4\u63a5|\u5148|\u6388\u6743))"
    r"[^?\u3002!\n]*\?"
    # Requests to respond and offers conditioned on the user approving.
    r"|(?:\u544a\u8bc9\u6211|\u56de\u6211\u4e00\u53e5|\u8bf7(?:\u4f60)?\u786e\u8ba4)[^\u3002!?\n]*"
    r"(?:\u6211\u5c31|\u6211(?:\u4f1a|\u53ef\u4ee5|.{0,10}\u7acb\u523b)|\?)"
    r"|(?:\u786e\u8ba4[^\u3002!?\n]*\u540e|\u4f60(?:\u70b9\u5934|\u56de\u4e00\u53e5))[,\s]*\u6211\u5c31"
    r"|\u5982\u679c\u4f60(?:\u540c\u610f|\u8ba4\u53ef|\u786e\u8ba4)"
    r"[^,\u3002!?\n]*,\s*\u6211(?:\u5c31|\u53ef\u4ee5|\u4f1a)"
    r"|\b(?:should|shall|can|may)\s+(?:i|we)\b[^?!.\n]*\?"
    r"|\b(?:would you like|do you want)\s+(?:me|us)\b[^?!.\n]*\?"
    r"|\b(?:please confirm|let me know)\s+(?:if|whether|which)\b"
    r"|\b(?:is it ok(?:ay)?|are you ok(?:ay)? with)\b[^?!.\n]*\?",
    re.IGNORECASE,
)
_ASSISTANT_ROW = TypeAdapter(tuple[int, str, str, str, str | None])


def _visible_body(payload: str, meta_json: str, source: str | None) -> str | None:
    marker = parse_reply_visibility(payload)
    if marker is not None and not marker[1]:
        return None
    meta = TimelineItemMeta.model_validate_json(meta_json)
    result = evaluate_assistant_payload_visibility(
        payload,
        reply_mode=meta.reply_mode,
        non_human_wake=bool(meta.non_human_wake),
        explicit_visibility=bool(meta.explicit_visibility),
        source=source,
    )
    return result.display_text if result.user_facing else None


def inputs_after_inline_questions(
    conn: Connection, received_times: list[datetime], previous_input: datetime | None
) -> set[int]:
    """Return positions of inputs immediately following a visible confirmation prompt.

    Input receipt and reply timestamps keep late-projected replies in conversation order.
    A card answer also consumes the preceding prompt. The caller only emits signals for chat.
    """
    if not received_times:
        return set()
    # julianday only bounds the read. Python compares full precision and uses seq to break
    # ties between assistant replies. A simultaneous reply cannot precede an input.
    lower = previous_input.isoformat() if previous_input is not None else None
    cursor = conn.execute(
        """
        SELECT seq, created_at, payload, meta_json, source
        FROM timeline_items
        WHERE kind = 'assistant_message' AND status <> 'streaming'
          AND body_state != 'unavailable'
          AND julianday(created_at) <= julianday(?)
          AND (? IS NULL OR julianday(created_at) >= julianday(?))
        """,
        (received_times[-1].isoformat(), lower, lower),
    )
    latest: dict[int, tuple[datetime, int, bool]] = {}
    while (raw := object_of(cursor.fetchone)) is not None:
        seq, created_at, payload, meta, source = _ASSISTANT_ROW.validate_python(raw, strict=True)
        at = datetime.fromisoformat(created_at)
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        position = bisect_right(received_times, at)
        if position == len(received_times) or (previous_input is not None and at < previous_input):
            continue
        prior = latest.get(position)
        if prior is not None and (at, seq) <= prior[:2]:
            continue
        body = _visible_body(payload, meta, source)
        if body and body.strip():
            prompt = _PROMPT.search(normalize("NFKC", body).replace("**", "")) is not None
            latest[position] = (at, seq, prompt)
    return {position for position, (_, _, is_prompt) in latest.items() if is_prompt}
