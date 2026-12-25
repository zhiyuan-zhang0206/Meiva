"""Pure stdlib shape guards, UTF-8 source decoding, and tracked Git listing helpers."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import TypeGuard

MANIFEST = "meizel.toml"
_BINARY_WINDOW = 8192


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def is_str_table(value: object) -> TypeGuard[dict[str, object]]:
    """Whether `value` is a `dict` whose keys are all strings."""
    return _is_raw_dict(value) and all(isinstance(key, str) for key in value)


def _is_mapping_of_objects(value: object, /) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, Mapping)


def is_mapping(value: object, /) -> TypeGuard[Mapping[str, object]]:
    """Whether `value` is a mapping whose keys are all strings."""
    return _is_mapping_of_objects(value) and all(isinstance(key, str) for key in value)


def is_object_list(value: object, /) -> TypeGuard[list[object]]:
    """Whether `value` is a list, narrowed to `list[object]` for strict type checking."""
    return isinstance(value, list)


def is_str_list(value: object) -> TypeGuard[list[str]]:
    """Whether `value` is a `list` whose items are all strings."""
    return is_object_list(value) and all(isinstance(item, str) for item in value)


def decode_source(data: bytes) -> str | None:
    """Decode UTF-8 source text, returning None for binary or invalid UTF-8 bytes."""
    if b"\x00" in data[:_BINARY_WINDOW]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def tracked_children(listing: str) -> dict[str, set[str]]:
    """Map tracked directory paths to their direct entries (excluding `meizel.toml`)."""
    if listing and not listing.endswith("\0"):
        raise ValueError("tracked Git paths are not NUL-terminated")
    children: dict[str, set[str]] = {}
    for name in listing.split("\0")[:-1]:
        path = PurePosixPath(name)
        if not path.parts or path.is_absolute() or ".." in path.parts or path.as_posix() != name:
            raise ValueError(f"invalid tracked Git path: {name!r}")
        if path.name == MANIFEST:
            continue
        for depth, child in enumerate(path.parts):
            children.setdefault("/".join(path.parts[:depth]), set()).add(child)
    return children
