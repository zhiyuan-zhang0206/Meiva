"""Pure stdlib contracts shared by repository rules under `scripts/rules/`.

Keeps strict pure rule modules independent of `meizel` and of any I/O adapter so
they only depend on immutable data shapes and standard-library helpers.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import NamedTuple, Protocol

__all__ = [
    "POLICY",
    "ImportFact",
    "PolicyLike",
    "is_test_path",
    "object_of",
]

POLICY = "meizel.policy.toml"
_TEST_DIR = re.compile(r"(^|/)tests?/")


class PolicyLike(Protocol):
    """Minimal read-only surface of a parsed `meizel.policy.toml`."""

    def names(self, rule: str, section: str) -> tuple[str, ...]: ...

    def reasons(self, rule: str, section: str) -> dict[str, str]: ...

    def section_shape(self, rule: str, section: str) -> str | None: ...


class ImportFact(NamedTuple):
    """Normalized source dependency edge consumed by repository boundary rules."""

    src: str
    dst: str
    line: int
    names: tuple[str, ...] = ()


def is_test_path(rel_path: str) -> bool:
    """Whether a repo-relative POSIX path sits inside any `test/` or `tests/` directory."""
    return _TEST_DIR.search(rel_path) is not None


def object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    """Invoke a callable typed as returning `Any` while widening its result to `object`."""
    return function(*args, **kwargs)
