# meiva:link meiva_builtins/features/memory/docs/memory-index-notes.md

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.log import logger
from base.packages.text_budget import LengthBudget, Level, Unit, evaluate, measure

MEMORY_INDEX_FILE = "MEMORY.md"

_PER_AGENT_MEMORY_DIRNAME = "memory"


def personal_memory_dir(workspace: Path) -> Path:
    return workspace / _PER_AGENT_MEMORY_DIRNAME


_NO_CONTENT = "(no content)"
DEFAULT_PERSONAL_INDEX_MAX_LINES = 200


@dataclass(frozen=True, slots=True)
class PersonalMemoryIndex:
    body: str
    raw_text: str
    lines: int
    maintenance_suffix: str
    over_cap: bool


def read_shared_memory_index(shared: Path) -> str | None:
    path = shared / MEMORY_INDEX_FILE
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("[shared-memory] unreadable index {}: {}", path, exc)
        return None
    return text or None


_OVER_CAP_NOTE = (
    "\n\n---\n[maintenance] This index is {lines} lines, over the "
    "{cap}-line soft cap — move detail into entry files and prune stale "
    "pointers to keep it lean."
)


def _per_agent_maintenance_suffix(text: str, *, cap: int) -> str:
    verdict = evaluate(text, LengthBudget(Unit.LINES, soft=max(cap, 0)))
    if verdict.level is Level.OK:
        return ""
    return _OVER_CAP_NOTE.format(lines=verdict.measured, cap=cap)


def read_personal_memory_index(
    mem_dir: Path,
    *,
    max_lines: int = DEFAULT_PERSONAL_INDEX_MAX_LINES,
    agent_id: UUID | None = None,
) -> PersonalMemoryIndex:
    path = mem_dir / MEMORY_INDEX_FILE
    try:
        mem_dir.mkdir(parents=True, exist_ok=True)
        if not path.is_file():
            logger.info(
                "[per-agent-memory] agent={} path={} — creating empty index", agent_id, path
            )
            path.write_text("", encoding="utf-8")
    except OSError as exc:
        logger.warning("[per-agent-memory] unable to initialize {}: {}", path, exc)
    text = ""
    if path.is_file():
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning("[per-agent-memory] unreadable index {}: {}", path, exc)
    body = text if text else _NO_CONTENT
    lines = measure(text, Unit.LINES)
    suffix = _per_agent_maintenance_suffix(text, cap=max_lines)
    return PersonalMemoryIndex(
        body=body,
        raw_text=text,
        lines=lines,
        maintenance_suffix=suffix,
        over_cap=bool(suffix),
    )
