"""What a transfer bundle holds and where each part of it goes.

A bundle is a tar stream: the header, then every item's entries, then the digests. An item is
one directory or file of the Agent with its own place on the target Host, named as a root both
Hosts know plus a path under it, because the two Hosts keep those roots in different places.
"""

from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Final, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    ValidationInfo,
)

HEADER_MEMBER: Final = "header.json"
DIGESTS_MEMBER: Final = "digests.json"
ITEMS_MEMBER: Final = "items"


class Root(StrEnum):
    """A directory both Hosts have, each at its own path."""

    HOST_HOME = "host_home"
    MEIVA_HOME = "meiva_home"
    CLAUDE_HOME = "claude_home"
    CODEX_HOME = "codex_home"


def _inside(path: str) -> str:
    if path.startswith("/") or ".." in PurePosixPath(path).parts:
        raise ValueError(f"not a path below its root: {path!r}")
    if path != str(PurePosixPath(path)) or path == ".":
        raise ValueError(f"not a plain path: {path!r}")
    return path


def _escaped(name: str) -> str:
    return name.encode("unicode_escape").decode("ascii")


def _unescaped(name: str, info: ValidationInfo) -> str:
    return name.encode("ascii").decode("unicode_escape") if info.mode == "json" else name


# A name in a file system may hold bytes that are not UTF-8. Python keeps them as surrogates,
# which JSON cannot hold, so there the name is escaped.
type _FileName = Annotated[
    str, PlainSerializer(_escaped, when_used="json"), AfterValidator(_unescaped)
]


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Destination(_Part):
    root: Annotated[Root, Field(strict=False)]
    path: Annotated[str, AfterValidator(_inside)]


class Header(_Part):
    transfer_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    items: Annotated[tuple[Destination, ...], Field(strict=False)]


class Entry(_Part):
    """One directory, file or symlink of an item; the item itself has the empty path."""

    path: _FileName
    kind: Literal["directory", "file", "link"]
    size: int = 0
    sha256: str = ""
    target: _FileName = ""


class Digests(_Part):
    """The content hash of every file member, by member name; it ends a complete bundle."""

    sha256: dict[_FileName, str]


type ItemEntries = Annotated[tuple[Entry, ...], Field(strict=False)]


class Manifest(_Part):
    """What the target staged: each item's destination and everything under it."""

    header: Header
    entries: Annotated[tuple[ItemEntries, ...], Field(strict=False)]
