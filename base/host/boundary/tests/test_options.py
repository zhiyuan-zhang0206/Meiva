# meiva:note
# `base.host.boundary.options`: the boundary from an argparse namespace to typed values.

from __future__ import annotations

import argparse
import enum
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest

from base.host.boundary.options import OptionsError, attribute, options


class _Mode(enum.Enum):
    FAST = "fast"


@dataclass(frozen=True)
class _Everything:
    name: str
    count: int
    ratio: float
    flag: bool
    where: Path | None
    names: list[str]
    pair: tuple[str, int]
    run: tuple[int, ...]
    mode: Literal["a", "b"]
    kind: _Mode
    table: dict[str, int] | None
    view: Mapping[str, Sequence[str]]
    hook: Callable[[int], int]
    opaque: object


def _namespace(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "name": "x",
        "count": 3,
        "ratio": 0.5,
        "flag": True,
        "where": None,
        "names": ["a", "b"],
        "pair": ("a", 1),
        "run": (1, 2),
        "mode": "a",
        "kind": _Mode.FAST,
        "table": {"k": 1},
        "view": {"k": ["v"]},
        "hook": abs,
        "opaque": 7,
        "unrelated": object(),
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_reads_every_declared_field_and_ignores_the_rest() -> None:
    opts = options(_namespace(where=Path("/somewhere")), _Everything)

    assert opts.name == "x"
    assert opts.where == Path("/somewhere")
    assert opts.kind is _Mode.FAST
    assert opts.names == ["a", "b"]
    assert not hasattr(opts, "unrelated")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("count", True),
        ("names", ["a", 1]),
        ("pair", (1, "a")),
        ("mode", "c"),
        ("table", {"k": "v"}),
    ],
)
def test_refuses_a_value_of_the_wrong_type(field: str, value: object) -> None:
    with pytest.raises(OptionsError, match=field):
        options(_namespace(**{field: value}), _Everything)


def test_nothing_is_defaulted() -> None:
    @dataclass(frozen=True)
    class Defaulted:
        name: str = "fallback"

    with pytest.raises(OptionsError, match="name is missing"):
        options(argparse.Namespace(), Defaulted)


def test_attribute_refuses_a_missing_or_foreign_value() -> None:
    with pytest.raises(OptionsError, match="site is missing"):
        attribute(argparse.Namespace(), "site", Path)
    with pytest.raises(OptionsError, match="site is str, not Path"):
        attribute(argparse.Namespace(site="/h"), "site", Path)
