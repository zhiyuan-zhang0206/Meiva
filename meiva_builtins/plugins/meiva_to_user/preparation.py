# meiva:link meiva_builtins/plugins/meiva_to_user/docs/meiva_to_user.md

from base.agents.to_user.models import DOCUMENT_FILENAME
from base.host.env.agent_slices import Cadence

from ._state import OVER_LIMIT, MeivaToUserState


def _reminder_text(count: int, limit: int) -> str:
    return (
        f"Your `{DOCUMENT_FILENAME}` panel is at {count} words; its soft limit is {limit}. "
        "Nothing was blocked or rewritten — this is a nudge to keep the panel easy to scan. "
        "In all user-visible surfaces, including conversation messages and `to_user.md`, normal Markdown links (`[label](path-or-url)`) are directly clickable by the user. Only Markdown, images, and videos are rendered. HTML files are not rendered; do not use HTML files to interact with or present reports to the user. "
        "Links and images in the panel are shown to the user like in a normal Markdown "
        "editor (clickable, images render), so detail can live in the files you link "
        "instead of on the page. A small task can carry its whole story on the page; as it "
        "grows, keep the page as the user's entry point — current state, decisions, next "
        "steps — and move the detail into linked files."
    )


def panel_update(
    recorded: MeivaToUserState,
    compact_version: int,
    *,
    words: int | None,
    limit: int,
    cadence: Cadence,
) -> tuple[MeivaToUserState, str | None]:
    bookmark = max(compact_version, recorded.last_seen_compact)
    reminded = set[str]() if bookmark > recorded.last_seen_compact else set(recorded.reminded)
    note = None
    if words is not None:
        if words <= limit:
            reminded.discard(OVER_LIMIT)
        elif cadence == "every_time" or OVER_LIMIT not in reminded:
            reminded.add(OVER_LIMIT)
            note = _reminder_text(words, limit)
    return MeivaToUserState(reminded=reminded, last_seen_compact=bookmark), note
