from __future__ import annotations

from dataclasses import dataclass

from base.host.boundary.json_values import is_object_dict


@dataclass(frozen=True, slots=True)
class Child:
    conversation_id: str
    label: str | None


def parse_child(raw: object) -> Child | None:
    if not is_object_dict(raw):
        return None
    conversation_id = raw.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id:
        return None
    descriptor = raw.get("subagentDescriptor")
    named = descriptor if is_object_dict(descriptor) else {}
    label = next(
        (
            value
            for key in ("role", "typeName")
            if isinstance(value := named.get(key), str) and value
        ),
        None,
    )
    return Child(conversation_id=conversation_id, label=label)
