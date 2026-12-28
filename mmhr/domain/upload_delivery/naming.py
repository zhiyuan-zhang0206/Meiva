# meiva:note
# What an attached file is called. A person's file keeps the name it had: only a character that
# cannot be part of one file name is replaced, and a name beyond the filesystem byte budget is
# shortened at its stem so the suffix survives.

from __future__ import annotations

import re
from pathlib import PurePosixPath

__all__ = ["MAX_NAME_BYTES", "clean_filename"]

# meiva:note
# Reserve the native create-only temporary name (`.<name>.<uuid>.tmp`, 38 bytes of overhead)
# inside the 255-byte filesystem limit.
MAX_NAME_BYTES = 217
_MAX_SUFFIX_BYTES = 32
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_UNTITLED = "untitled"


def _bytes(text: str) -> int:
    return len(text.encode())


def _fit(stem: str, budget: int) -> str:
    return stem.encode()[: max(budget, 0)].decode(errors="ignore")


def _split(name: str) -> tuple[str, str]:
    suffix = PurePosixPath(name).suffix
    if _bytes(suffix) > _MAX_SUFFIX_BYTES:
        return name, ""
    return name[: len(name) - len(suffix)], suffix


def _bounded(stem: str, suffix: str) -> str:
    return _fit(stem, MAX_NAME_BYTES - _bytes(suffix)) + suffix


# meiva:note
# The file name a browser-supplied name becomes: its last path component (a `/` or `\` is a
# directory separator, never part of the name), with each control character, line separator and
# direction mark replaced by `_`, and other unicode and spaces kept. A name that is empty or only
# dots is `untitled`; one beyond the filesystem byte budget loses the end of its stem and keeps its
# suffix.
def clean_filename(raw: str) -> str:
    name = _UNSAFE.sub("_", raw.replace("\\", "/").rsplit("/", 1)[-1])
    if name.strip(" .") == "":
        return _UNTITLED
    if _bytes(name) <= MAX_NAME_BYTES:
        return name
    stem, suffix = _split(name)
    shortened = _bounded(stem, suffix)
    return shortened if shortened.strip(" .") else _UNTITLED
