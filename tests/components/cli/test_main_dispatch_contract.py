from __future__ import annotations

import ast
from pathlib import Path


def _declares_exempt_gate(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = (
        func.id
        if isinstance(func, ast.Name)
        else func.attr
        if isinstance(func, ast.Attribute)
        else None
    )
    if name != "ProcessDbGate":
        return False
    return any(
        arg.arg == "exempt" and isinstance(arg.value, ast.Constant) and arg.value.value is True
        for arg in node.keywords
    )


# meiva:note
# The exempt gate skips the cluster's code-version minimum. Its one holder was the CLI's operator
# database factory, retired with the data plane, so no production entry may declare one now; a new
# holder is a decision to make in review, not a line to add here.
def test_no_production_entry_declares_exempt_admission() -> None:
    root = Path(__file__).resolve().parents[3]
    skipped = {"tests", "ui", "docs", "node_modules", "assets", "demos"}
    callers: set[str] = set()
    for top in sorted(root.iterdir()):
        if top.name.startswith(".") or top.name in skipped or not top.is_dir():
            continue
        for path in sorted(top.rglob("*.py")):
            if "tests" in path.relative_to(root).parts:
                continue
            text = path.read_text()
            if "ProcessDbGate" not in text:
                continue
            for node in ast.walk(ast.parse(text)):
                if _declares_exempt_gate(node):
                    callers.add(path.relative_to(root).as_posix())
    assert callers == set()
