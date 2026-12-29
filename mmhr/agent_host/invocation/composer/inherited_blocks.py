# meiva:note
# The inherited-memory decisions as values: how each ancestor's `memory/INHERIT.md` body is clipped
# to the two size caps, and the note text that results. Warnings travel back as strings for the
# caller to log.
# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from base.api_contracts.host.agents.ancestor_wire import AncestorLayer
from base.packages.text_budget import Unit, measure

_FRONTMATTER_OPEN = "---\n"

_FRAMING = (
    "Memory your ancestors chose to share with descendants (depth {depth}, "
    "nearest ancestor first). Use it as remembered guidance; verify "
    "facts that conflict with current evidence."
)
_BLOCK_TRUNCATION = "[truncated at {cap} chars — full entry: {source}]"
_TOTAL_TRUNCATION = (
    "[truncated: the {budget}-char inherited-memory budget is reached — omitted or cut short: "
    "{sources}]"
)


@dataclass(frozen=True)
class EntryBlocks:
    ancestor: AncestorLayer
    entry_path: str
    blocks: tuple[str, ...]


@dataclass(frozen=True)
class SizeCaps:
    block_chars: int
    total_chars: int


@dataclass(frozen=True)
class InheritedContent:
    text: str
    block_count: int
    section_count: int
    warnings: tuple[str, ...]


def _frontmatter_body(content: str) -> str:
    if not content.startswith(_FRONTMATTER_OPEN):
        return content
    parts = content.split(_FRONTMATTER_OPEN, 2)
    return parts[2] if len(parts) >= 3 else content


# meiva:note
# The body of an ancestor's `memory/INHERIT.md`, with optional leading YAML frontmatter and
# surrounding whitespace stripped.
def extract_inherit_body(text: str) -> str:
    return _frontmatter_body(text.replace("\r\n", "\n")).strip()


# meiva:note
# Where an entry's file lives: its path on the Host that holds the ancestor, which may not be this
# one, so a clipped or budget-dropped entry can still be found.
def _source(entry: EntryBlocks) -> str:
    return f"{entry.ancestor.host}:{entry.entry_path}"


def clip_inherit_body(body: str, *, source: str, max_chars: int) -> tuple[str, str | None]:
    chars = measure(body, Unit.CHARS)
    if max_chars > 0 and chars > max_chars:
        warning = f"block in {source} is {chars} chars — truncated to {max_chars}"
        clipped = (
            f"{body[:max_chars].rstrip()}\n{_BLOCK_TRUNCATION.format(cap=max_chars, source=source)}"
        )
        return clipped, warning
    return body, None


def _clip_blocks(entry: EntryBlocks, cap: int) -> tuple[str, list[str]]:
    texts: list[str] = []
    warnings: list[str] = []
    source = _source(entry)
    for block in entry.blocks:
        clipped, warning = clip_inherit_body(block, source=source, max_chars=cap)
        texts.append(clipped)
        if warning is not None:
            warnings.append(warning)
    return "\n\n".join(texts), warnings


def _ref(row: AncestorLayer) -> str:
    return str(row.uuid) if row.alias is None else f"#{row.alias} {row.uuid}"


def _section(entry: EntryBlocks, text: str) -> str:
    label = f" ({entry.ancestor.label})" if entry.ancestor.label else ""
    return f"## ancestor {_ref(entry.ancestor)}{label} — {_source(entry)}\n\n{text}"


# meiva:note
# The inherited-memory note text, or `None` when no ancestor declared a block.
#
# One section per entry, nearest ancestor first as given. The per-block cap clips first; the total
# budget then clips the crossing section to its remainder and omits the rest behind one marker.
# A cap of 0 disables that limit.
def render_inherited(
    entries: Sequence[EntryBlocks], *, depth: int, caps: SizeCaps
) -> InheritedContent | None:
    if not any(entry.blocks for entry in entries):
        return None
    warnings: list[str] = []
    sections: list[str] = []
    used = 0
    omitted: list[str] | None = None
    for index, entry in enumerate(entries):
        if not entry.blocks:
            continue
        text, clipped = _clip_blocks(entry, caps.block_chars)
        warnings.extend(clipped)
        chars = measure(text, Unit.CHARS)
        if caps.total_chars > 0 and used + chars > caps.total_chars:
            remaining = max(caps.total_chars - used, 0)
            warnings.append(
                f"total budget of {caps.total_chars} chars reached at {_source(entry)} — truncated"
            )
            if remaining > 0:
                sections.append(_section(entry, text[:remaining].rstrip()))
            omitted = [_source(row) for row in entries[index:] if row.blocks]
            break
        used += chars
        sections.append(_section(entry, text))
    body = "\n\n".join(sections)
    if omitted is not None:
        body += "\n\n" + _TOTAL_TRUNCATION.format(
            budget=caps.total_chars, sources=", ".join(omitted)
        )
    return InheritedContent(
        text=f"{_FRAMING.format(depth=depth)}\n\n{body}",
        block_count=sum(len(entry.blocks) for entry in entries),
        section_count=len(sections),
        warnings=tuple(warnings),
    )
