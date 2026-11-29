from pathlib import Path

from base.log import logger

from .inherited_blocks import (
    DEFAULT_INHERIT_MAX_BLOCK_CHARS,
    clip_inherit_body,
    extract_inherit_body,
)

INHERIT_FILE = "INHERIT.md"


# meiva:link meiva_builtins/plugins/meiva_memory/docs/memory-inheritance.md
def read_workspace_inherit(
    mem_dir: Path,
    *,
    agent_id: int,
    max_block_chars: int = DEFAULT_INHERIT_MAX_BLOCK_CHARS,
) -> str | None:
    entry = mem_dir / INHERIT_FILE
    if not entry.is_file():
        return None
    try:
        raw = entry.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("[inherited-memory] unreadable entry {}: {}", entry, exc, agent_id=agent_id)
        return None
    body = extract_inherit_body(raw)
    if not body:
        return None
    clipped, warning = clip_inherit_body(body, entry_path=str(entry), max_chars=max_block_chars)
    if warning is not None:
        logger.warning("[inherited-memory] {}", warning, agent_id=agent_id)
    return clipped
