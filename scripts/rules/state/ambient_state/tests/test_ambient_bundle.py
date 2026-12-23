from __future__ import annotations

import ast
import pathlib
import textwrap

from scripts.rules.state import ambient_state
from scripts.rules.state.ambient_state.module import Tree
from scripts.rules.state.ambient_state.tests.conftest import CONFIG

_BUNDLE_SOURCE = """
    from meiva_meta_harness.wiring_bundle import root_bundle

    @root_bundle
    class GatewayWiring:
        db: object
"""


def _sites(
    root: pathlib.Path, source: str, rel: str = "meiva_meta_harness/routers/thing.py"
) -> dict[str, int]:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    measured = ambient_state.measure(tree, rel, _tree(root), CONFIG)
    return {key.split("::", 1)[1]: len(lines) for key, lines in measured.items()}


def _define_bundle(root: pathlib.Path) -> None:
    path = root / "meiva_meta_harness/wiring.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(_BUNDLE_SOURCE), encoding="utf-8")


def test_a_parameter_annotation_naming_a_bundle_is_a_site(tmp_path: pathlib.Path) -> None:
    _define_bundle(tmp_path)
    source = "from meiva_meta_harness.wiring import GatewayWiring\n\ndef f(w: GatewayWiring) -> None: ...\n"
    assert _sites(tmp_path, source) == {"bundle-leak:GatewayWiring": 1}


def test_the_defining_module_may_use_its_own_bundle(tmp_path: pathlib.Path) -> None:
    _define_bundle(tmp_path)
    source = textwrap.dedent(_BUNDLE_SOURCE) + "\n\ndef build() -> GatewayWiring: ...\n"
    assert _sites(tmp_path, source, "meiva_meta_harness/wiring.py") == {}


def test_importing_a_bundle_to_unpack_it_is_not_an_annotation(tmp_path: pathlib.Path) -> None:
    _define_bundle(tmp_path)
    source = "from meiva_meta_harness.wiring import GatewayWiring\n\n\ndef f():\n    return GatewayWiring(db=None)\n"
    assert _sites(tmp_path, source) == {}


# meiva:note
# The files a test wrote under `root`, as the tree the rule is handed.
def _tree(root: pathlib.Path) -> Tree:
    files = {path.relative_to(root).as_posix() for path in root.rglob("*.py")}
    dirs = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_dir()}
    return Tree(files, lambda rel: (root / rel).read_text(encoding="utf-8"), dirs)
