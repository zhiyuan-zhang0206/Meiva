"""One message of Claude Code's cross-session messaging: the line a sender writes, the row it becomes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from base.host.boundary.json_values import is_object_dict

# meiva:note
# Every open session listens on an inbox socket for messages of other processes of the same user
# (https://code.claude.com/docs/en/cross-session-messaging#the-sessions-inbox-socket). The page names the socket and
# its rules but not the line, which is what the CLI's own `SendMessage` writes (observed on CLI 2.1.354). Claude Code
# reads the sender from the `<cross-session-message>` element, tells the model that the user did not type the message,
# and never takes it as the user's approval, so the element always names who really sent it.
_ELEMENT = "cross-session-message"


@dataclass(frozen=True, slots=True)
class PeerMessage:
    message_id: str
    sender: str | None
    body: str


def peer_line(message: PeerMessage) -> bytes:
    """The line that puts `message` into a session through its inbox socket."""
    if message.sender is None or not message.sender.replace(" ", "").isalnum():
        raise ValueError("A cross-session message needs a plain sender name")
    body = message.body.replace(f"</{_ELEMENT}", f"</ {_ELEMENT}")
    content = f'<{_ELEMENT} from-name="{message.sender}">\n{body}\n</{_ELEMENT}>'
    frame = {
        "msgV": 1,
        "msg_id": message.message_id,
        "type": "user",
        "message": {"role": "user", "content": content},
        "priority": "next",
    }
    return json.dumps(frame, ensure_ascii=False).encode() + b"\n"


def peer_message(row: Mapping[str, object]) -> PeerMessage | None:
    """The message a transcript row records: a `user` row, or a `queued_command` taken mid-turn."""
    attachment = row.get("attachment")
    origin = (attachment if is_object_dict(attachment) else row).get("origin")
    if not is_object_dict(origin) or origin.get("kind") != "peer":
        return None
    message_id, name, body = origin.get("msg_id"), origin.get("name"), origin.get("body")
    if not isinstance(message_id, str) or not isinstance(body, str):
        return None
    return PeerMessage(message_id, name if isinstance(name, str) else None, body)
