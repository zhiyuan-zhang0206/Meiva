from typing import Literal

from base.agents.messages.reply_intent import parse_reply_visibility, resolve_agent_reply


def public_reply(text: str, mode: Literal["naive", "prefix"]) -> str | None:
    if mode == "prefix":
        body, visible = resolve_agent_reply(text, non_human_wake=False, delivery_mode=mode)
        return body if visible else None
    explicit = parse_reply_visibility(text)
    if explicit is not None:
        body, visible = explicit
        return body if visible else None
    return text if mode == "naive" and text.strip() else None


def public_reply_blocks(blocks: tuple[str, ...], mode: Literal["naive", "prefix"]) -> str | None:
    if mode == "naive":
        return public_reply("\n".join(blocks), mode)
    return (
        "\n".join(body for block in blocks if (body := public_reply(block, mode)) is not None)
        or None
    )
