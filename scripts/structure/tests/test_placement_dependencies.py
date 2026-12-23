from __future__ import annotations

import ast
import itertools
import json
import os
import pathlib

import pytest

from scripts.structure import placement
from scripts.structure.imports import cache
from scripts.structure.tests.patch_repo import make_repo, write

ARGS = "meiva_meta_harness/cli/parsers/args.py"
_versions = itertools.count(1)


def _edit(root: pathlib.Path, rel: str, text: str) -> None:
    path = write(root, rel, text)
    stamp = 1_800_000_000_000_000_000 + next(_versions) * 1_000_000
    os.utime(path, ns=(stamp, stamp))


@pytest.fixture
def root(tmp_path: pathlib.Path) -> pathlib.Path:
    return make_repo(
        tmp_path,
        {
            "meiva_meta_harness/cli/parsers/__init__.py": "",
            ARGS: "def parse():\n    return None\n",
        },
    )


TOPS = placement.CODE_TOPS


def _edges(cache_root: pathlib.Path) -> dict[str, set[str]]:
    index = placement.ModuleIndex(cache_root)
    return {
        rel: {
            ref.module
            for ref in placement.collect_references(ast.parse(statements), index)
            if ref.kind == "import"
        }
        for rel, statements in cache.production_imports(
            cache_root, TOPS, read_source=lambda path: path.read_text(encoding="utf-8")
        ).items()
    }


@pytest.fixture
def cache_root(tmp_path: pathlib.Path) -> pathlib.Path:
    return make_repo(
        tmp_path,
        {
            "meiva_meta_harness/cli/commands/run.py": (
                "import os\nfrom meiva_meta_harness.cli.commands import _util\n\n\n"
                "def main():\n    from base.net import retry\n\n    return retry\n"
            ),
            "meiva_meta_harness/cli/commands/tests/test_run.py": "from meiva_meta_harness.cli.commands import run\n",
            "meiva_meta_harness/cli/commands/docs/example.py": "from meiva_meta_harness.cli.commands import run\n",
            "meiva_meta_harness/cli/commands/sub/__init__.py": "from . import worker\nfrom .. import run\n",
            "meiva_meta_harness/cli/commands/sub/worker.py": "",
        },
    )


def _statements(cache_root: pathlib.Path) -> dict[str, str]:
    return cache.production_imports(
        cache_root, TOPS, read_source=lambda path: path.read_text(encoding="utf-8")
    )


def test_it_keeps_the_absolute_first_party_import_statements(cache_root: pathlib.Path) -> None:
    found = _statements(cache_root)
    assert found["meiva_meta_harness/cli/commands/run.py"].splitlines() == [
        "from meiva_meta_harness.cli.commands import _util",
        "from base.net import retry",
    ]
    assert set(found["meiva_meta_harness/cli/commands/sub/__init__.py"].splitlines()) == {
        "from meiva_meta_harness.cli.commands.sub import worker",
        "from meiva_meta_harness.cli.commands import run",
    }
    assert found["meiva_meta_harness/cli/commands/sub/worker.py"] == ""


@pytest.mark.parametrize(
    "damage",
    [
        "not json",
    ],
)
def test_a_damaged_or_foreign_cache_is_rebuilt(cache_root: pathlib.Path, damage: str) -> None:
    fresh = _statements(cache_root)
    (cache_root / cache.CACHE_PATH).write_text(damage, encoding="utf-8")
    assert _statements(cache_root) == fresh
    assert json.loads((cache_root / cache.CACHE_PATH).read_text(encoding="utf-8"))["files"]


def test_a_cache_hit_still_resolves_against_the_current_tree(cache_root: pathlib.Path) -> None:
    _edit(
        cache_root,
        "meiva_meta_harness/cli/commands/run.py",
        "from meiva_meta_harness.cli.commands import helper\n",
    )
    before = _edges(cache_root)["meiva_meta_harness/cli/commands/run.py"]
    assert before == {"meiva_meta_harness.cli.commands"}

    _edit(cache_root, "meiva_meta_harness/cli/commands/helper.py", "VALUE = 1\n")
    warm = _edges(cache_root)
    (cache_root / cache.CACHE_PATH).unlink()
    assert warm == _edges(cache_root)
    assert warm["meiva_meta_harness/cli/commands/run.py"] == {
        "meiva_meta_harness.cli.commands.helper"
    }
