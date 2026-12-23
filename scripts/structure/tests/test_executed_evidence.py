from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts.structure import placement
from scripts.structure.placement import IncompleteReferenceEvidenceError

_PATH = "scripts/tests/test_probe.py"


def test_unknown_execution_keeps_known_references_but_legacy_list_fails(tmp_path: Path) -> None:
    (tmp_path / "base").mkdir()
    (tmp_path / "base" / "config.py").touch()
    tree = ast.parse(
        "import sys, subprocess, base.config\nsubprocess.run([sys.executable, '-c', make_code()])"
    )
    index = placement.ModuleIndex(tmp_path)
    evidence = placement.collect_reference_evidence(tree, index, _PATH)
    assert [r.module for r in evidence.refs] == ["base.config"]
    assert len(evidence.unresolved) == 1
    with pytest.raises(
        IncompleteReferenceEvidenceError, match=r"scripts/tests/test_probe\.py:2:"
    ) as raised:
        placement.collect_references(tree, index, _PATH)
    assert raised.value.evidence == evidence
