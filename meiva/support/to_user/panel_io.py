# meiva:link meiva_builtins/features/to_user/docs/meiva_to_user.md

import asyncio
from pathlib import Path

from base.agents.to_user.limits import ToUserLimits
from base.log import logger
from base.packages.text_budget import count_words
from base.paths import workspace_dir
from meiva.support.to_user.document import read_document


async def read_panel_words(agent_id: int, *, home: Path, limits: ToUserLimits) -> int | None:
    try:
        document = await asyncio.to_thread(
            read_document,
            workspace_dir(agent_id, home=home),
            limits=limits,
        )
    except (OSError, ValueError):
        logger.opt(exception=True).warning(
            "to_user soft limit: the panel could not be read; no reminder"
        )
        return None
    return count_words(document.content or "")
