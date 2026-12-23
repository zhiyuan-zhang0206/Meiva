import ast
from pathlib import Path

import pytest

from scripts.structure import placement
from scripts.structure.imports import facts
from scripts.structure.tests.patch_repo import make_repo


def evidence(
    root: Path, text: str, path: str = "meiva_meta_harness/cli/tests/test_probe.py"
) -> facts.Evidence:
    return facts.collect(
        ast.parse(text), path, placement.ModuleIndex(root), tops=("base", "meiva", "cli")
    )


def test_relative_symbol_and_submodule_imports_have_exact_doors(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    found = evidence(
        root, "from .. import retry\nfrom ..retry import backoff\n", "base/net/tests/test_retry.py"
    )
    assert [fact.target for fact in found.records] == ["base.net.retry", "base.net.retry"]
    assert found.unknown == ()
    index = placement.ModuleIndex(root)
    assert index.file("base.net.retry") == "base/net/retry.py"
    assert index.file("base") == "base/__init__.py"
    assert index.file("base.missing") is None


def test_relative_literal_dynamic_import_and_opaque_input(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path),
        "from importlib import import_module as load\nload('.retry', 'base.net')\nload('requests')\ndef opaque(name):\n load(name)\n",
    )
    assert [fact.target for fact in found.records] == ["base.net.retry"]
    assert len(found.unknown) == 1
    assert found.unknown[0].line == 5


def test_local_shadow_does_not_pollute_global_dynamic_alias(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path),
        "import importlib as loader\ndef unrelated(loader):\n loader.import_module('meiva.missing')\nloader.import_module('base.net.retry')\n",
    )
    assert [fact.target for fact in found.records] == ["base.net.retry"]
    assert found.unknown == ()


def test_literal_python_module_and_embedded_imports_share_resolution(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path),
        "import sys, subprocess\nsubprocess.run([sys.executable, '-m', 'base.net.retry'])\nsubprocess.run([sys.executable, '-c', 'from base.db import pool'])\n",
    )
    assert {(fact.kind, fact.target) for fact in found.records} == {
        (facts.FactKind.PYTHON_MODULE, "base.net.retry"),
        (facts.FactKind.EMBEDDED_IMPORT, "base.db.pool"),
    }
    assert found.unknown == ()


def test_resource_chain_keeps_only_final_path_and_known_missing_target(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path),
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[3]\n(ROOT / 'base' / 'future.txt').read_text()\n",
    )
    assert [(fact.kind, fact.target) for fact in found.records] == [
        (facts.FactKind.RESOURCE, "base/future.txt")
    ]
    assert found.unknown == ()


@pytest.mark.parametrize(
    "read",
    [
        "open('base/data.txt')",
    ],
)
def test_recognized_resource_read_without_anchor_is_unknown(tmp_path: Path, read: str) -> None:
    found = evidence(
        make_repo(tmp_path),
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[3]\n" + read,
    )
    assert found.records == ()
    assert len(found.unknown) == 1
    assert found.unknown[0].kind == facts.FactKind.RESOURCE


def test_known_external_absolute_resource_does_not_depend_on_checkout(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path), "from pathlib import Path\nPath('/etc/hosts').read_text()\n"
    )
    assert found.records == found.unknown == ()


@pytest.mark.parametrize(
    "callee",
    [
        "replace",
    ],
)
def test_literal_mock_patch_target_is_a_runtime_import(tmp_path: Path, callee: str) -> None:
    found = evidence(
        make_repo(tmp_path),
        f"from unittest.mock import patch as replace\n{callee}('base.net.retry._sleep')\n",
    )
    assert [fact.target for fact in found.records] == ["base.net.retry"]
    assert found.unknown == ()


def test_opaque_mock_patch_target_retains_its_runtime_gap(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path),
        "from unittest.mock import patch\ndef load(target):\n return patch(target)\n",
    )
    assert found.records == ()
    assert len(found.unknown) == 1
    assert found.unknown[0].line == 3


def test_module_name_and_literal_tables_bound_dynamic_imports(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path),
        "import importlib\n"
        "_LAZY = {'retry': '.retry', 'pool': 'base.db.pool'}\n"
        "_MODULES = {'base.config': 1, 'meiva.agents.api': 2}\n"
        "def load(name):\n"
        "    return importlib.import_module(_LAZY[name], 'base.net')\n"
        "def every():\n"
        "    for module in _MODULES:\n"
        "        importlib.import_module(module)\n"
        "importlib.import_module(f'{__name__}_helper'.replace('_helper', ''))\n"
        "importlib.import_module(f'{__name__}'.rpartition('.')[0])\n"
        "importlib.import_module(__name__)\n",
        path="base/net/__init__.py",
    )
    assert [fact.target for fact in found.records] == [
        "base.net.retry",
        "base.db.pool",
        "base.config",
        "meiva.agents.api",
        "base.net",
    ]
    assert len(found.unknown) == 2


def test_mutated_or_spread_tables_stay_unknown(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path),
        "import importlib\n"
        "_A = {'x': 'base.config'}\n"
        "_A['y'] = 'base.db.pool'\n"
        "_B = ['base.config']\n"
        "_B.append('base.db.pool')\n"
        "_C = {**_A}\n"
        "importlib.import_module(_A['x'])\n"
        "for module in _B:\n"
        "    importlib.import_module(module)\n"
        "importlib.import_module(_C['x'])\n",
    )
    assert found.records == ()
    assert len(found.unknown) == 3


@pytest.mark.parametrize(
    "expression",
    [
        "Path(f'/{name}').read_text()",
    ],
)
def test_open_ended_absolute_prefixes_are_not_external(tmp_path: Path, expression: str) -> None:
    root = make_repo(tmp_path)
    found = evidence(
        root,
        f"from pathlib import Path\nROOT = {str(root)!r}\ndef read(name):\n    {expression}\n",
    )
    assert len(found.unknown) == 1


def test_write_only_opens_are_outputs_not_inputs(tmp_path: Path) -> None:
    found = evidence(
        make_repo(tmp_path),
        "from pathlib import Path\n"
        "def emit(path, name):\n"
        "    Path(path).open('w')\n"
        "    open(name, mode='ab')\n"
        "    Path(path).open('r+')\n",
    )
    assert found.records == ()
    assert [gap.kind for gap in found.unknown] == [facts.FactKind.RESOURCE]


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        ("resource.read_bytes()", "read_bytes"),
        ("open(resource, 'wb')", None),
    ],
)
def test_read_operations_require_eager_reads_or_proven_open_modes(
    tmp_path: Path, operation: str, expected: str | None
) -> None:
    found = evidence(
        make_repo(tmp_path),
        "from pathlib import Path\nresource = Path(__file__).resolve().parents[3] / 'base/data.txt'\n"
        + operation,
    )
    assert [read.operation for read in found.resource_reads] == (
        [] if expected is None else [expected]
    )


@pytest.mark.parametrize(
    "loader",
    [
        "from importlib.util import spec_from_file_location as load\nload('probe', resource)",
    ],
)
def test_known_read_cannot_hide_an_unsupported_file_loader(tmp_path: Path, loader: str) -> None:
    found = evidence(
        make_repo(tmp_path),
        "from pathlib import Path\nresource = Path(__file__).resolve().parents[3] / 'base/net/retry.py'\n"
        "resource.read_text()\n" + loader,
    )
    assert [read.target for read in found.resource_reads] == ["base/net/retry.py"]
    assert len(found.unknown) == 1
    assert found.unknown[0].kind == facts.FactKind.DYNAMIC_IMPORT
    assert "File-loader" in found.unknown[0].reason
