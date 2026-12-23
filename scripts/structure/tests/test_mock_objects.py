import ast
from pathlib import Path

import pytest

from scripts.structure import placement
from scripts.structure.imports import facts
from scripts.structure.tests.patch_repo import make_repo


def evidence(root: Path, text: str) -> facts.Evidence:
    return facts.collect(
        ast.parse(text),
        "meiva_meta_harness/cli/tests/test_probe.py",
        placement.ModuleIndex(root),
        tops=placement.CODE_TOPS,
    )


@pytest.mark.parametrize(
    "source",
    [
        "import os\npatch.dict(os.environ, {})",
    ],
)
def test_stdlib_mapping_object_does_not_use_string_importer(tmp_path: Path, source: str) -> None:
    found = evidence(make_repo(tmp_path), "from unittest.mock import patch\n" + source)
    assert found.records == found.unknown == ()


@pytest.mark.parametrize(
    "source",
    [
        "import base.net.retry as target\npatch.multiple(target, backoff=None)",
    ],
)
def test_module_object_keeps_static_import_without_dynamic_gap(tmp_path: Path, source: str) -> None:
    found = evidence(make_repo(tmp_path), "from unittest.mock import patch\n" + source)
    assert [(record.kind, record.target) for record in found.records] == [
        (facts.FactKind.IMPORT, "base.net.retry")
    ]
    assert found.unknown == ()


@pytest.mark.parametrize(
    "source",
    [
        "import os\ndef run(os):\n return patch.dict(os.environ)",
        "import os\nos = source\npatch.dict(os.environ)",
    ],
)
def test_unproven_object_target_stays_unknown(tmp_path: Path, source: str) -> None:
    found = evidence(make_repo(tmp_path), "from unittest.mock import patch\n" + source)
    assert len(found.unknown) == 1
    assert "not bounded literal text" in found.unknown[0].reason


@pytest.mark.parametrize(
    "callee",
    [
        "patch.dict",
    ],
)
def test_string_forms_continue_to_import_target(tmp_path: Path, callee: str) -> None:
    found = evidence(
        make_repo(tmp_path),
        f"from unittest.mock import patch\n{callee}('base.net.retry.REGISTRY')\n",
    )
    assert [(record.kind, record.target) for record in found.records] == [
        (facts.FactKind.DYNAMIC_IMPORT, "base.net.retry")
    ]
    assert found.unknown == ()
