import ast
from pathlib import Path

from scripts.structure import placement
from scripts.structure.tests.patch_repo import make_repo


def test_dynamic_top_level_module_is_evidence(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    evidence = placement.collect_reference_evidence(
        ast.parse('import importlib\nimportlib.import_module("meiva")'),
        placement.ModuleIndex(root),
        "scripts/tests/test_probe.py",
    )
    assert [ref.module for ref in evidence.refs] == ["meiva"]
    assert evidence.unresolved == []
