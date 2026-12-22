"""Size previews (lines / chars / bytes) with bounded archives protected by current context references.

Soft crop files have their own namespace: the legacy hard-overflow ring cannot
evict them. Meiva Harness execs for one agent are serial. Only unreferenced soft files
are candidates for eviction, and an exhausted budget leaves the output inline.
"""

import hashlib
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from langchain_core.messages import AIMessage, BaseMessage

from base.host.atomic_io import write_bytes_atomic
from base.log import logger
from meiva_harness.lm.content import content_blocks, message_addl_kwargs, message_content


# meiva:note
# The crop knobs `crop_output` reads, as values. A plain dataclass keeps this module off the
# config chain: naming a settings class would import configuration modules (and
# with it pydantic_settings) into every exec child's lite boot, because this module sits on
# the `meiva_harness.agent.graph` import path. The exec node builds one per result from the
# turn's sandbox settings.
@dataclass(frozen=True)
class CropLimits:
    exec_output_crop_after_lines: int
    exec_output_crop_after_chars: int
    exec_output_crop_after_bytes: int
    exec_output_crop_head_lines: int
    exec_output_crop_tail_lines: int
    exec_output_crop_archive_max_bytes: int


# Both archive kinds: soft crops (`crop_<digest>`) and hard overflows (`exec_<timestamp>`).
ARCHIVE_NAME = re.compile(r"\b(?:crop_[0-9a-f]{32}|exec_\d{8}_\d{6}_\d{6})\.txt\b")


def format_crop_preview(
    output: str,
    path: Path,
    *,
    after_lines: int,
    after_chars: int,
    after_bytes: int,
    head_lines: int,
    tail_lines: int,
) -> str | None:
    """Return a smaller preview or None; pure so offline tuning uses real markers.

    The trigger is a three-way OR - too many lines, too many characters, or
    too many UTF-8 bytes; `after_lines == 0` disables soft cropping entirely.
    """
    if after_lines == 0:
        return None
    lines = output.splitlines(keepends=True)
    count = len(lines)
    if count <= head_lines + tail_lines:
        return None
    if (
        count <= after_lines
        and len(output) <= after_chars
        and len(output.encode("utf-8")) <= after_bytes
    ):
        return None
    head = "".join(lines[:head_lines])
    tail = "".join(lines[-tail_lines:])
    marker = (
        f"[output cropped: {count:,} lines, {len(output):,} chars; "
        f"showing first {head_lines} + last {tail_lines} lines; "
        f"full output at {path} (read or grep it)]"
    )
    preview = head + ("" if head.endswith("\n") else "\n") + marker + "\n" + tail
    return preview if len(preview) < len(output) else None


# meiva:note
# The same content has the same filename; the archive directory is per agent, so agents never share
# a file. Matching the basename also keeps references safe when a context note quotes a relative
# workspace path.
def archive_references(messages: Sequence[BaseMessage]) -> set[str]:
    referenced: set[str] = set()
    for message in messages:
        referenced.update(ARCHIVE_NAME.findall(message.text))
        content = message_content(message)
        if isinstance(content, list):
            for block in content_blocks(content):
                if isinstance(block, dict) and block.get("type") in {
                    "thinking",
                    "reasoning",
                    "tool_use",
                }:
                    referenced.update(ARCHIVE_NAME.findall(str(block)))
        if isinstance(message, AIMessage):
            # execute_code arguments are model-visible context too, even when
            # the accompanying assistant text is empty.
            referenced.update(ARCHIVE_NAME.findall(str(message.tool_calls)))
            referenced.update(ARCHIVE_NAME.findall(str(message.invalid_tool_calls)))
            metadata = message_addl_kwargs(message)
            referenced.update(ARCHIVE_NAME.findall(str(metadata.get("reasoning_content", ""))))
    return referenced


# meiva:note
# The archive file name of one output: the first 128 bits of its SHA-256, so the same output
# archived twice is one file.
def _digest_name(encoded: bytes) -> str:
    return f"crop_{hashlib.sha256(encoded).hexdigest()[:32]}.txt"


# meiva:note
# Whether `incoming` (a file of `size` bytes) fits the budget, evicting unreferenced files. A file
# already named `incoming` holds the same bytes (the name is their digest) and is rewritten in
# place, so it counts once, as the incoming file, and is never evicted for itself.
def _make_room(
    directory: Path, size: int, budget: int, referenced: set[str], *, incoming: str
) -> bool:
    if size > budget:
        return False
    existing: list[tuple[Path, int, float]] = []
    for path in directory.glob("crop_*.txt"):
        metadata = path.lstat()
        if (
            path.name != incoming
            and ARCHIVE_NAME.fullmatch(path.name)
            and stat.S_ISREG(metadata.st_mode)
        ):
            existing.append((path, metadata.st_size, metadata.st_mtime))
    protected_bytes = sum(size for path, size, _ in existing if path.name in referenced)
    if protected_bytes + size > budget:
        return False
    total = sum(size for _, size, _ in existing) + size
    for path, old_size, _ in sorted(existing, key=lambda entry: entry[2]):
        if total <= budget:
            break
        if path.name not in referenced:
            path.unlink()
            total -= old_size
    return True


def crop_output(
    output: str,
    directory: Path,
    config: CropLimits,
    *,
    referenced_messages: Sequence[BaseMessage],
    max_chars: int,
) -> str | None:
    """Archive before returning a preview; capacity/storage failures keep the body."""
    encoded = output.encode("utf-8")
    path = directory / _digest_name(encoded)
    preview = format_crop_preview(
        output,
        path,
        after_lines=config.exec_output_crop_after_lines,
        after_chars=config.exec_output_crop_after_chars,
        after_bytes=config.exec_output_crop_after_bytes,
        head_lines=config.exec_output_crop_head_lines,
        tail_lines=config.exec_output_crop_tail_lines,
    )
    if preview is None or len(preview) > max_chars:
        return None
    try:
        if not _make_room(
            directory,
            len(encoded),
            config.exec_output_crop_archive_max_bytes,
            archive_references(referenced_messages) | set(ARCHIVE_NAME.findall(output)),
            incoming=path.name,
        ):
            logger.info("Soft output crop skipped: referenced archives or output fill byte budget")
            return None
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_bytes_atomic(path, encoded, mode=0o600, sync_file=False, suppress_cleanup_error=True)
    except OSError as exc:
        logger.warning("Soft output crop skipped: archive unavailable ({error})", error=exc)
        return None
    return preview
