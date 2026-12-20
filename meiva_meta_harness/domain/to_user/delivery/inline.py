from base.agents.messages.reply_intent import parse_reply_visibility


def visible_inline_content(content: str) -> str | None:
    """Resolve an explicit display body, including an optional reply visibility marker."""
    if not content.strip():
        return None
    visibility = parse_reply_visibility(content)
    if visibility is None:
        return content
    body, visible = visibility
    return body if visible else None
