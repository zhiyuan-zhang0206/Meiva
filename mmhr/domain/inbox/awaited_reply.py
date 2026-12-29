"""Whether the user waits for an answer to a stored message.

The user does when they wrote something: a message, or a question answered with words. An answer
that only picks options or skips has all it needs once the Agent acts on it. The producer of the
answer knows which one it is and marks it in the row's `payload_json` with
`"awaits_reply": false`; an answer without the mark counts as written.
"""

from __future__ import annotations

import json

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

AWAITS_REPLY = "awaits_reply"
WORDLESS_ANSWER_PAYLOAD = '{"awaits_reply":false}'
"""The `payload_json` of a question answer in which the user wrote nothing."""


def awaits_reply(kind: InboxKind, payload_json: str | None) -> bool:
    """Whether the user waits for an answer to this stored inbox row."""
    if kind is not InboxKind.QUESTION_ANSWER:
        return kind is InboxKind.USER
    if payload_json is None:
        return True
    payload = object_of(json.loads, payload_json)
    return not (is_object_dict(payload) and payload.get(AWAITS_REPLY) is False)
