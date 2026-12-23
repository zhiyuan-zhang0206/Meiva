import ast

import pytest

from scripts.structure.imports import bindings


@pytest.mark.parametrize(
    ("source", "root_scope", "names"),
    [
        (
            "def outer():\n local = before\n def inner(arg=default):\n  hidden = body\n after = local\n",
            True,
            ["local", "before", "default", "after", "local"],
        ),
    ],
)
def test_local_names_follow_scope_boundaries(
    source: str, root_scope: bool, names: list[str]
) -> None:
    tree = ast.parse(source)
    scope = tree.body[0] if root_scope else tree
    if isinstance(scope, ast.Assign):
        scope = scope.value

    found = [
        node.id
        for node in bindings.local_nodes(scope, iter_children=ast.iter_child_nodes)
        if isinstance(node, ast.Name)
    ]

    assert found == names


def test_binding_scan_keeps_rebinding_and_attribute_writes_opaque() -> None:
    tree = ast.parse(
        "import subprocess\nsubprocess.run = replacement\n"
        "name = 'first'\nname = 'second'\n"
        "try:\n pass\nexcept Exception as failure:\n pass\n"
    )
    scope = bindings.Scope(tree, "probe.py")
    assert scope.strings(ast.Name(id="name")) is None
    assert scope.stores["failure"] == 1
    target = ast.parse("subprocess.run", mode="eval").body
    assert scope.unmodified_origin(target) == ""
