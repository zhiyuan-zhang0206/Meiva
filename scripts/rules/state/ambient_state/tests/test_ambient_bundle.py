from __future__ import annotations

import ast
import pathlib
import textwrap

from scripts.rules.state import ambient_state
from scripts.rules.state.ambient_state.bundle import bundles_defined_in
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


def test_a_return_attribute_and_nested_annotation_count_too(tmp_path: pathlib.Path) -> None:
    _define_bundle(tmp_path)
    source = """
        from meiva_meta_harness.wiring import GatewayWiring as W

        def make() -> W: ...

        class Holder:
            wiring: list[W]
    """
    assert _sites(tmp_path, source) == {"bundle-leak:W": 2}


def test_the_defining_module_may_use_its_own_bundle(tmp_path: pathlib.Path) -> None:
    _define_bundle(tmp_path)
    source = textwrap.dedent(_BUNDLE_SOURCE) + "\n\ndef build() -> GatewayWiring: ...\n"
    assert _sites(tmp_path, source, "meiva_meta_harness/wiring.py") == {}


def test_importing_a_bundle_to_unpack_it_is_not_an_annotation(tmp_path: pathlib.Path) -> None:
    _define_bundle(tmp_path)
    source = "from meiva_meta_harness.wiring import GatewayWiring\n\n\ndef f():\n    return GatewayWiring(db=None)\n"
    assert _sites(tmp_path, source) == {}


def test_a_class_without_the_marker_is_not_a_bundle(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "meiva_meta_harness/plain.py"
    path.parent.mkdir(parents=True)
    path.write_text("class Plain:\n    pass\n", encoding="utf-8")
    source = "from meiva_meta_harness.plain import Plain\n\ndef f(p: Plain) -> None: ...\n"
    assert _sites(tmp_path, source) == {}


# meiva:note
# The files a test wrote under `root`, as the tree the rule is handed.
def _tree(root: pathlib.Path) -> Tree:
    files = {path.relative_to(root).as_posix() for path in root.rglob("*.py")}
    dirs = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_dir()}
    return Tree(files, lambda rel: (root / rel).read_text(encoding="utf-8"), dirs)


def _counting_tree(root: pathlib.Path) -> tuple[Tree, dict[str, int]]:
    reads: dict[str, int] = {}
    files = {path.relative_to(root).as_posix() for path in root.rglob("*.py")}
    dirs = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_dir()}

    def read(rel: str) -> str | None:
        reads[rel] = reads.get(rel, 0) + 1
        return (root / rel).read_text(encoding="utf-8")

    return Tree(files, read, dirs), reads


def test_every_importer_reads_the_defining_module_once(tmp_path: pathlib.Path) -> None:
    # meiva:note
    # Which bundle classes an import names is answered from the tree's own cache (`bundle_names`),
    # so a module imported by many files is read and parsed once. Before the cache, a whole-tree run
    # parsed the same module once per importer.
    _define_bundle(tmp_path)
    importers: list[str] = []
    for index in range(5):
        rel = f"meiva_meta_harness/routers/thing{index}.py"
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "from meiva_meta_harness.wiring import GatewayWiring\n\n\n"
            f"def f{index}(w: GatewayWiring) -> None: ...\n",
            encoding="utf-8",
        )
        importers.append(rel)
    tree, reads = _counting_tree(tmp_path)
    for rel in importers:
        source = (tmp_path / rel).read_text(encoding="utf-8")
        assert ambient_state.measure(ast.parse(source), rel, tree, CONFIG) == {
            f"{rel}::bundle-leak:GatewayWiring": [4]
        }
    assert reads["meiva_meta_harness/wiring.py"] == 1


def test_a_read_that_failed_is_asked_again(tmp_path: pathlib.Path) -> None:
    # meiva:note
    # Only an answer read from the tree is kept: a read that failed has to be asked again, or one
    # transient miss becomes a permanent "this module defines no bundle". The second module pins
    # the key: a cache that held one answer for every module would answer it with the first one.
    _define_bundle(tmp_path)
    other = tmp_path / "meiva_meta_harness/other.py"
    other.write_text(
        "from meiva_meta_harness.wiring_bundle import root_bundle\n\n\n"
        "@root_bundle\nclass OtherWiring:\n    db: object\n",
        encoding="utf-8",
    )
    reads = {"meiva_meta_harness/wiring.py": 0}
    files = {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*.py")}
    dirs = {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*") if path.is_dir()}

    def read(rel: str) -> str | None:
        if rel == "meiva_meta_harness/wiring.py":
            reads[rel] += 1
            if reads[rel] == 1:
                return None
        return (tmp_path / rel).read_text(encoding="utf-8")

    tree = Tree(files, read, dirs)
    assert bundles_defined_in(tree, "meiva_meta_harness.wiring") == frozenset()
    assert bundles_defined_in(tree, "meiva_meta_harness.wiring") == frozenset({"GatewayWiring"})
    assert bundles_defined_in(tree, "meiva_meta_harness.other") == frozenset({"OtherWiring"})
    assert bundles_defined_in(tree, "meiva_meta_harness.other") == frozenset({"OtherWiring"})
    assert reads["meiva_meta_harness/wiring.py"] == 2
