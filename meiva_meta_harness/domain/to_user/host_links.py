"""Resolve local file preview paths without filesystem scope restrictions."""

import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

_MAC_TEMP = (
    ("/tmp", "/private/tmp"),  # noqa: S108 - a namespace alias, not a temporary-file creation
    ("/var/tmp", "/private/var/tmp"),  # noqa: S108 - a namespace alias
    ("/var/folders", "/private/var/folders"),
)

# The web client refuses the same ones. Any other character can stand in a name: macOS puts a narrow
# no-break space into the name of a screenshot, and an emoji can hold a joiner.
_NOT_IN_A_NAME = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def written_path(href: str) -> str:
    uri = urlsplit(href)
    if uri.scheme not in ("", "file") or uri.query or uri.netloc.lower() not in ("", "localhost"):
        raise ValueError("Only local file links can be opened")
    if href.startswith("//") or (uri.scheme == "file" and not href.lower().startswith("file://")):
        raise ValueError("Only local file links can be opened")
    name = unquote(uri.path, errors="strict")
    if not name or _NOT_IN_A_NAME.search(name) or "\\" in name or name.startswith("//"):
        raise ValueError("The file link has an invalid path")
    return name


def _temporary_alias(target: Path, *, darwin: bool) -> Path:
    if darwin:
        for old, new in _MAC_TEMP:
            if target.is_relative_to(old):
                return Path(new) / target.relative_to(old)
    return target


@dataclass(frozen=True, slots=True)
class LinkedFilePolicy:
    user_home: Path
    darwin: bool = False

    def target(self, workspace: Path, href: str, *, document: Path | None = None) -> Path:
        raw = written_path(href)
        if raw == "~" or raw.startswith("~/"):
            located = self.user_home / raw[2:]
        elif raw.startswith("~"):
            raise ValueError("The link must use the host account home")
        else:
            located = (document.parent if document is not None else workspace) / raw
        return _temporary_alias(Path(posixpath.normpath(located)), darwin=self.darwin)
