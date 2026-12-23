from __future__ import annotations

import ast
import pathlib
import textwrap

import pytest

from scripts.rules.state import ambient_state
from scripts.rules.state.ambient_state import Config
from scripts.rules.state.ambient_state.module import Tree
from scripts.rules.state.ambient_state.tests.conftest import CONFIG


def _write(root: pathlib.Path, name: str, content: str) -> pathlib.Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    return path


def _sites(
    root: pathlib.Path,
    source: str,
    rel: str = "base/mod.py",
    files: dict[str, str] | None = None,
    config: Config = CONFIG,
) -> dict[str, int]:
    for name, content in (files or {}).items():
        _write(root, name, content)
    path = _write(root, rel, source)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    measured = ambient_state.measure(tree, rel, _tree(root), config)
    return {key.split("::", 1)[1]: len(lines) for key, lines in measured.items()}


@pytest.mark.parametrize(
    "value",
    [
        "{}",
    ],
)
def test_an_empty_container_is_ambient_state(tmp_path: pathlib.Path, value: str) -> None:
    sites = _sites(tmp_path, f"_REGISTRY = {value}\n")

    assert sites == {"ambient-container:_REGISTRY": 1}


@pytest.mark.parametrize(
    "mutation",
    [
        "_TABLE.update(extra)",
    ],
)
def test_a_filled_table_is_ambient_when_the_module_mutates_it(
    tmp_path: pathlib.Path, mutation: str
) -> None:
    source = f"_TABLE = {{'a': [1]}}\n\ndef fill(extra, v):\n    {mutation}\n"

    assert _sites(tmp_path, source) == {"ambient-container:_TABLE": 1}


def test_a_constant_table_nobody_mutates_is_not_ambient(tmp_path: pathlib.Path) -> None:
    source = """
        _NAMES = ["a", "b"]
        _TABLE = {"a": 1}
        _SQUARES = {n: n * n for n in range(4)}
    """
    assert _sites(tmp_path, source) == {}


def test_a_holder_object_is_an_ambient_instance(tmp_path: pathlib.Path) -> None:
    source = """
        class _State:
            def __init__(self):
                self.ready = False

        _STATE = _State()
    """
    assert _sites(tmp_path, source) == {"ambient-instance:_STATE": 1}


@pytest.mark.parametrize(
    "definition",
    [
        (
            "from dataclasses import dataclass\n\n@dataclass(frozen=True)\n"
            "class _Limits:\n    cap: int\n\n_LIMITS = _Limits(3)"
        ),
    ],
    ids=[
        "frozen-dataclass",
    ],
)
def test_an_instance_of_a_value_class_is_not_ambient(
    tmp_path: pathlib.Path, definition: str
) -> None:
    assert _sites(tmp_path, definition + "\n") == {}


@pytest.mark.parametrize(
    "line",
    [
        "_RX = re.compile('a+')",
        "_LOG = logging.getLogger('x')",
    ],
)
def test_wiring_pure_constants_and_write_only_handles_are_not_ambient(
    tmp_path: pathlib.Path, line: str
) -> None:
    header = (
        "import asyncio, hashlib, logging, re, threading\n"
        "from datetime import timedelta\nfrom pathlib import Path\n"
        "from typing import TypeVar\nfrom fastapi import APIRouter, FastAPI\n"
        "from pydantic import TypeAdapter\n\n"
    )
    assert _sites(tmp_path, header + line + "\n") == {}


@pytest.mark.parametrize(
    "line",
    [
        "_V = ContextVar('v')",
    ],
)
def test_a_contextvar_is_its_own_rule_not_wiring(tmp_path: pathlib.Path, line: str) -> None:
    header = "import contextvars\nfrom contextvars import ContextVar\nfrom contextvars import ContextVar as CV\n\n"

    assert _sites(tmp_path, header + line + "\n") == {"contextvar:_V": 1}


@pytest.mark.parametrize(
    ("decorator", "args", "rule"),
    [
        ("@functools.lru_cache(maxsize=1)", "", "hidden-singleton"),
        ("@functools.cache", "key", "hidden-cache"),
    ],
)
def test_a_memoized_module_function_is_a_hidden_singleton_or_cache(
    tmp_path: pathlib.Path, decorator: str, args: str, rule: str
) -> None:
    source = f"import functools\nfrom functools import lru_cache\n\n{decorator}\ndef load({args}):\n    return 1\n"

    assert _sites(tmp_path, source) == {f"{rule}:load": 1}


def test_a_cached_property_is_per_instance_and_not_reported(tmp_path: pathlib.Path) -> None:
    source = """
        from functools import cached_property

        class Box:
            @cached_property
            def value(self):
                return 1
    """
    assert _sites(tmp_path, source) == {}


def test_a_function_that_rebinds_a_global_is_reported_once_per_function(
    tmp_path: pathlib.Path,
) -> None:
    source = """
        _CLIENT = None

        def open_client():
            global _CLIENT
            _CLIENT = object()

        def close_client():
            global _CLIENT
            _CLIENT = None

        def use():
            global _CLIENT
            return _CLIENT
    """
    assert _sites(tmp_path, source) == {"global-rebind:_CLIENT": 2}


def test_a_local_of_the_same_name_without_a_global_declaration_is_not_a_rebind(
    tmp_path: pathlib.Path,
) -> None:
    source = "_N = 0\n\ndef f():\n    _N = 1\n    return _N\n"

    assert _sites(tmp_path, source) == {}


def test_assigning_an_attribute_of_another_first_party_module_is_foreign(
    tmp_path: pathlib.Path,
) -> None:
    provider = "CURRENT = None\n"
    source = """
        import base.provider as provider

        def enter(name):
            provider.CURRENT = name
    """
    assert _sites(tmp_path, source, files={"base/provider.py": provider}) == {
        "foreign-rebind:base.provider.CURRENT": 1
    }


def test_assigning_to_third_party_modules_objects_or_self_is_not_foreign(
    tmp_path: pathlib.Path,
) -> None:
    source = """
        import sys

        class Box:
            def __init__(self):
                self.value = 1

        def tweak(thing):
            sys.stdout = None
            thing.value = 2
    """
    assert _sites(tmp_path, source) == {}


def test_a_mutable_class_attribute_is_shared_state(tmp_path: pathlib.Path) -> None:
    source = """
        class Registry:
            _items = {}
            _seen: set[str] = set()
    """
    assert _sites(tmp_path, source) == {
        "class-level-container:Registry._items": 1,
        "class-level-container:Registry._seen": 1,
    }


def test_declared_fields_are_not_shared_state_but_a_classvar_is(tmp_path: pathlib.Path) -> None:
    source = """
        from dataclasses import dataclass, field
        from enum import Enum
        from typing import ClassVar

        @dataclass
        class Config:
            tags: list[str] = field(default_factory=list)
            registry: ClassVar[dict[str, int]] = {}

        class Mode(Enum):
            A = {}
    """
    assert _sites(tmp_path, source) == {"class-level-container:Config.registry": 1}


# meiva:note
# The files a test wrote under `root`, as the tree the rule is handed.
def _tree(root: pathlib.Path) -> Tree:
    files = {path.relative_to(root).as_posix() for path in root.rglob("*.py")}
    dirs = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_dir()}
    return Tree(files, lambda rel: (root / rel).read_text(encoding="utf-8"), dirs)
