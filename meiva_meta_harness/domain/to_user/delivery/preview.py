"""Preview text for the unread-output notification body."""

from __future__ import annotations

import re

PREVIEW_LIMIT = 140

_MARKDOWN_NOISE = re.compile(r"(?m)^\s{0,3}(?:#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+)|[*_`~]+")


def _links_as_text(content: str) -> str:
    """`[text](target)` and `![text](target)` as `text`, in one pass over the content.

    A pattern would search for the end of a link again from every `[` of a message."""
    parts: list[str] = []
    kept = at = 0
    while (opened := content.find("[", at)) != -1:
        closed = content.find("]", opened)
        if closed == -1:
            break
        at = closed + 1
        if not content.startswith("(", at):
            continue
        end = content.find(")", at)
        if end == -1:
            break
        image = opened > kept and content[opened - 1] == "!"
        parts += (content[kept : opened - image], content[opened + 1 : closed])
        kept = at = end + 1
    return "".join((*parts, content[kept:]))


# meiva:note
# The opening of the latest delivery as a banner line: links keep their text, Markdown markers go,
# whitespace collapses, and the cut lands on the limit with an ellipsis. The caller has already
# dropped the visibility prefix with its one owner (`normalize_last_message_text`). It is not
# translated: the text is the agent's own words.
# meiva:link meiva_meta_harness/domain/to_user/delivery/README.md
def unread_preview(content: str) -> str:
    text = _MARKDOWN_NOISE.sub("", _links_as_text(content))
    text = " ".join(text.split())
    if len(text) <= PREVIEW_LIMIT:
        return text
    return text[: PREVIEW_LIMIT - 1].rstrip() + "…"
