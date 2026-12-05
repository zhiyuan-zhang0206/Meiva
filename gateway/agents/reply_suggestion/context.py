# meiva:note
# Bounded, provenance-bearing inputs for user reply drafting across agents.

import json
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from fastapi import HTTPException
from psycopg import Connection
from psycopg.rows import dict_row

from base.agents.history.checkpoint import CheckpointReadError, load_checkpoint_messages
from base.agents.history.timeline import TimelineItem, build_timeline_items
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.to_user.delivery.reference import StoredPublication, read_publications
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import Database
from gateway.message_admission.harness import agent_harness

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SuggestionContext:
    parts: tuple[tuple[str, str], ...]
    offer_text: str
    has_prompt: bool
    has_messages: bool

    @property
    def text(self) -> str:
        return _render(self.parts)


def _render(parts: tuple[tuple[str, str], ...]) -> str:
    return "\n\n".join(f"[{label}]\n{text}" for label, text in parts)


def _publication_excerpt(item: StoredPublication, body: str) -> dict[str, object]:
    return {"id": item.id, "content": body[:1600], "suggestions": item.suggestions}


def _stored_publications(publications: Iterable[StoredPublication]) -> list[dict[str, object]]:
    stored: list[dict[str, object]] = []
    for item in publications:
        if item.mode is not UserDeliveryMode.SDK:
            stored.append({"id": item.id, "reference": True})
        elif item.content is not None:
            stored.append(_publication_excerpt(item, item.content))
    return stored


def read_context(
    conn: Connection,
    agent_id: int,
    resolved: list[tuple[StoredPublication, str | None]] | None = None,
) -> SuggestionContext:
    if resolved is None:
        recent = read_publications(conn, agent_id, newest=True, limit=5)
        resolved = [(item, item.content) for item in recent]
    publications = [_publication_excerpt(item, body) for item, body in resolved if body is not None]
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT id,title,content,question FROM agent_questions WHERE agent_id=%s "
            "AND resolved_at IS NULL ORDER BY id DESC LIMIT 5",
            (agent_id,),
        )
        questions = cur.fetchall()
        cur.execute(
            "SELECT f.id,o.agent_id,o.context,f.candidate,f.outcome,f.sent_text "
            "FROM reply_suggestion_feedback f JOIN reply_suggestion_offers o ON o.id=f.offer_id "
            "ORDER BY f.id DESC LIMIT 20"
        )
        feedback = cur.fetchall()
    for row in questions:
        row["content"] = (row["content"] or "")[:1600]
    for row in feedback:
        row["context"] = row["context"][:800]
        row["sent_text"] = (row["sent_text"] or "")[:1600]

    def sections(
        formal: list[dict[str, object]], examples: list[dict[str, object]]
    ) -> tuple[tuple[str, str], ...]:
        return tuple(
            (label, json.dumps(list(reversed(rows)), ensure_ascii=False))
            for label, rows in [
                ("Formal messages", formal),
                ("Open questions", questions),
                ("Explicit user feedback across agents", examples),
            ]
            if rows
        )

    stored_publications = _stored_publications(item for item, _ in resolved)
    return SuggestionContext(
        sections(publications, feedback),
        _render(sections(stored_publications, [])),
        bool(questions or any(body is not None and item.suggestions for item, body in resolved)),
        bool(publications or questions),
    )


def read_conversation_items(
    db: Database,
    agent_id: int,
    *,
    inputs: TimestampPolicy,
    record_items: Sequence[TimelineItem] = (),
) -> list[TimelineItem]:
    with db.connect() as conn:
        harness = agent_harness(conn, agent_id)
    if harness != "meiva":
        return list(record_items)
    try:
        messages = load_checkpoint_messages(db, agent_id)
    except CheckpointReadError as exc:
        _log.warning("reply suggestion checkpoint unavailable for agent %s: %r", agent_id, exc)
        raise HTTPException(
            status_code=503, detail=f"Checkpoint history unavailable for agent {agent_id}"
        ) from exc
    items, _ = build_timeline_items(messages, inputs=inputs)
    return items
