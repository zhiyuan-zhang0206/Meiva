from __future__ import annotations

import ast
import pathlib

import pytest

from scripts.structure import placement
from scripts.structure.tests.patch_repo import make_repo, write


@pytest.fixture
def root(tmp_path: pathlib.Path) -> pathlib.Path:
    return make_repo(tmp_path)


@pytest.mark.parametrize(
    ("rel", "text", "module", "name"),
    [
        (
            "base/net/tests/test_relative.py",
            "from ..retry import backoff as call",
            "base.net.retry",
            "call",
        ),
        ("base/net/__init__.py", "from .retry import backoff as call", "base.net.retry", "call"),
    ],
)
def test_relative_imports_resolve_module_members_and_local_aliases(
    root: pathlib.Path, rel: str, text: str, module: str, name: str
) -> None:
    refs = placement.collect_references(ast.parse(text), placement.ModuleIndex(root), rel)
    assert [(ref.module, ref.names) for ref in refs] == [(module, (name,))]


def test_reexported_member_keeps_its_import_door_as_dependency(root: pathlib.Path) -> None:
    write(root, "base/net/__init__.py", "from .retry import backoff\n")
    tree = ast.parse("from base.net import backoff as call\n")
    refs = placement.collect_references(
        tree, placement.ModuleIndex(root), "meiva_meta_harness/cli/commands/run.py"
    )
    assert [(ref.module, ref.names) for ref in refs] == [("base.net", ("call",))]
