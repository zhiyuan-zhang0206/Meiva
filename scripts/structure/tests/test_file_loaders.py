import ast
from pathlib import Path

import pytest

from scripts.structure import placement
from scripts.structure.imports import facts
from scripts.structure.tests.patch_repo import make_repo


@pytest.mark.parametrize(
    "operation",
    [
        "",
    ],
)
def test_unexecuted_or_changed_file_loader_remains_unknown(tmp_path: Path, operation: str) -> None:
    root = make_repo(tmp_path, {"base/net/probe.py": "import base.db.pool\n"})
    text = (
        "from pathlib import Path\n"
        "from importlib.util import spec_from_file_location, module_from_spec\n"
        "ROOT = Path(__file__).resolve().parents[3]\n"
        "spec = spec_from_file_location('probe', ROOT / 'base/net/probe.py')\n"
        "module = module_from_spec(spec)\n" + operation
    )
    if operation:
        text += "spec.loader.exec_module(module)\n"
    found = facts.collect(
        ast.parse(text),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base", "meiva", "cli"),
    )
    assert found.unknown
    assert found.file_executions == ()


def test_loaded_source_unknown_is_not_masked_by_known_execution(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"base/net/probe.py": "helper().read_text()\n"})
    text = (
        "from pathlib import Path\n"
        "from importlib.util import spec_from_file_location, module_from_spec\n"
        "ROOT = Path(__file__).resolve().parents[3]\n"
        "spec = spec_from_file_location('probe', ROOT / 'base/net/probe.py')\n"
        "module = module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
    )
    found = facts.collect(
        ast.parse(text),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base", "meiva", "cli"),
    )
    assert len(found.file_executions) == 1
    assert any("base/net/probe.py:1" in gap.reason for gap in found.unknown)


_PREFIX = (
    "from pathlib import Path\n"
    "from importlib.util import spec_from_file_location, module_from_spec\n"
    "ROOT = Path(__file__).resolve().parents[3]\n"
    "spec = spec_from_file_location('probe', ROOT / 'base/net/probe.py')\n"
    "module = module_from_spec(spec)\n"
)


@pytest.mark.parametrize(
    "operation",
    [
        "if enabled:\n spec.loader.exec_module(module)\n",
    ],
)
def test_changed_escaped_or_conditional_chains_remain_unknown(
    tmp_path: Path, operation: str
) -> None:
    root = make_repo(tmp_path, {"base/net/probe.py": "import base.db.pool\n"})
    found = facts.collect(
        ast.parse(_PREFIX + operation),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base",),
    )
    assert found.unknown
    assert found.file_executions == ()


def test_file_source_uses_the_proven_runtime_namespace(tmp_path: Path) -> None:
    root = make_repo(
        tmp_path,
        {
            "base/net/probe.py": "import importlib\nimportlib.import_module(f'{__name__}.leaf')\n",
            "base/runtime/__init__.py": "",
            "base/runtime/leaf.py": "",
        },
    )
    text = _PREFIX.replace("'probe'", "'base.runtime'") + "spec.loader.exec_module(module)\n"
    found = facts.collect(
        ast.parse(text),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base",),
    )
    assert found.unknown == ()
    assert [(item.target, item.name) for item in found.file_executions] == [
        ("base/net/probe.py", "base.runtime")
    ]
    loaded = [fact for fact in found.records if fact.via == "file-loader"]
    assert all(fact.kind is facts.FactKind.RESOURCE for fact in loaded)
    assert "base/runtime/leaf.py" in {fact.target for fact in loaded}
    assert "base/runtime/__init__.py" in {fact.target for fact in loaded}


@pytest.mark.parametrize(
    "body",
    [
        None,
    ],
)
def test_missing_or_invalid_loaded_source_stays_unknown(tmp_path: Path, body: bytes | None) -> None:
    root = make_repo(tmp_path)
    if body is not None:
        (root / "base/net/probe.py").write_bytes(body)
    found = facts.collect(
        ast.parse(_PREFIX + "spec.loader.exec_module(module)\n"),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base",),
    )
    assert found.unknown
    assert found.file_executions == ()


def test_plain_aliases_prove_execution_before_a_later_escape(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"base/net/probe.py": "import base.db.pool\n"})
    text = (
        _PREFIX + "alias = spec\nloaded = module\nalias.loader.exec_module(loaded)\nsink(alias)\n"
    )
    found = facts.collect(
        ast.parse(text),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base",),
    )
    assert found.unknown == ()
    assert len(found.file_executions) == 1
    assert "base/db/pool.py" in {fact.target for fact in found.records}


@pytest.mark.parametrize(
    "write",
    [
        "(ROOT / 'base/net/probe.py').write_text('import other_dependency')",
    ],
)
@pytest.mark.parametrize(
    "position",
    [
        "before_spec",
    ],
)
def test_prior_known_or_unknown_source_writes_block_execution_proof(
    tmp_path: Path, write: str, position: str
) -> None:
    root = make_repo(tmp_path, {"base/net/probe.py": "import base.db.pool\n"})
    text = (
        _PREFIX.replace("spec =", write + "\nspec =")
        if position == "before_spec"
        else _PREFIX + write + "\n"
    ) + "spec.loader.exec_module(module)\n"
    found = facts.collect(
        ast.parse(text),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base",),
    )
    assert found.unknown
    assert found.file_executions == ()
    assert (root / "base/net/probe.py").read_text() == "import base.db.pool\n"


@pytest.mark.parametrize(
    "operation",
    [
        "(ROOT / 'base/net/probe.py').write_text('import other_dependency')",
    ],
)
def test_writes_after_execution_do_not_erase_an_earlier_source_proof(
    tmp_path: Path, operation: str
) -> None:
    root = make_repo(tmp_path, {"base/net/probe.py": "import base.db.pool\n"})
    found = facts.collect(
        ast.parse(_PREFIX + "spec.loader.exec_module(module)\n" + operation + "\n"),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base",),
    )
    assert found.unknown == ()
    assert len(found.file_executions) == 1


@pytest.mark.parametrize(
    "operation",
    [
        "rewrite(source)",
    ],
)
def test_source_path_passed_to_opaque_operations_retains_unknown(
    tmp_path: Path, operation: str
) -> None:
    root = make_repo(tmp_path, {"base/net/probe.py": "import base.db.pool\n"})
    prefix = _PREFIX.replace(
        "spec =", "source = ROOT / 'base/net/probe.py'\n" + operation + "\nspec ="
    ).replace("'probe', ROOT / 'base/net/probe.py'", "'probe', source")
    found = facts.collect(
        ast.parse(prefix + "spec.loader.exec_module(module)\n"),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=("base",),
    )
    assert found.unknown
    assert found.file_executions == ()
