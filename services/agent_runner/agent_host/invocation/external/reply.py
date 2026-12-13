from typing import Literal

from base.agents.messages.reply_intent import parse_reply_visibility


def public_reply(text: str, mode: Literal["naive", "prefix"]) -> str | None:
    explicit = parse_reply_visibility(text)
    if explicit is not None:
        body, visible = explicit
        return body if visible else None
    return text if mode == "naive" and text.strip() else None
