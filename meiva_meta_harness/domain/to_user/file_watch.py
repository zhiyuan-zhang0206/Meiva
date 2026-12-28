# meiva:link meiva_meta_harness/fleet/README.md
"""The files a page has on show, and hearing that one of them changed."""

import asyncio
import unicodedata
from collections.abc import Callable, Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, TypeAdapter
from watchfiles import awatch  # pyright: ignore[reportUnknownVariableType]

from base.agents.to_user.models import WorkspaceDocumentKind
from meiva_meta_harness.domain.to_user.host_workspace import HostFileTarget

# The file on show and the workspace document.
MAX_WATCHED = 2
# Characters of all targets together, which travel in the stream's address.
MAX_WATCH_CHARS = 8192
# Changes this close together are one.
_DEBOUNCE_MS = 400
_STEP_MS = 50


class WatchedDocument(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    document: WorkspaceDocumentKind


type WatchTarget = WatchedDocument | HostFileTarget

_TARGET: TypeAdapter[WatchTarget] = TypeAdapter(WatchTarget)


def parse_watch(values: Sequence[str]) -> tuple[WatchTarget, ...]:
    """Each value is one target as JSON; `ValueError` for anything else or too much."""
    if len(values) > MAX_WATCHED or sum(map(len, values)) > MAX_WATCH_CHARS:
        raise ValueError("Too many watched files")
    return tuple(_TARGET.validate_json(value) for value in values)


def _spelling(path: Path) -> str:
    """The same for every way to write a name. macOS opens a file by another case or Unicode form
    than it was made with, and reports a change under the name on disk. Where the two are different
    files, a change of one is heard for both."""
    return unicodedata.normalize("NFC", str(path)).casefold()


async def watch_files(
    paths: Sequence[Path | None], changed: Callable[[int], None], stop: asyncio.Event
) -> None:
    """Call `changed` with the index of a path until `stop` is set: once when the watch stands,
    so nothing before it is missed, and after each change of the file, also its removal and
    return. The directory is watched, since many writers rename a new file over the old one."""
    watched = {
        index: path for index, path in enumerate(paths) if path is not None and path.parent.is_dir()
    }
    if not watched:
        return
    batches = awatch(
        *{path.parent for path in watched.values()},
        watch_filter=None,
        recursive=False,
        force_polling=False,
        debounce=_DEBOUNCE_MS,
        step=_STEP_MS,
        stop_event=stop,
    )
    pending = asyncio.ensure_future(anext(batches, None))
    # The watch stands once `awatch` first waits.
    await asyncio.sleep(0)
    for index in watched:
        changed(index)
    while (batch := await pending) is not None:
        touched = {_spelling(Path(path)) for _, path in batch}
        for index, path in watched.items():
            if _spelling(path) in touched:
                changed(index)
        pending = asyncio.ensure_future(anext(batches, None))
