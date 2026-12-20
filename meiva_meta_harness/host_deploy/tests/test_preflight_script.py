from __future__ import annotations

import ast
import importlib.util

from meiva_meta_harness.host_deploy.node_deploy import PREFLIGHT_SCRIPT


def _imported_modules(script: str) -> list[str]:
    tree = ast.parse(script)
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.append(node.module)
    return modules


def test_preflight_script_imports_resolve() -> None:
    modules = _imported_modules(PREFLIGHT_SCRIPT)
    meiva_modules = [name for name in modules if name.startswith("meiva_meta_harness.")]
    assert meiva_modules, f"no meiva_meta_harness imports found in PREFLIGHT_SCRIPT: {modules!r}"
    missing = [name for name in modules if importlib.util.find_spec(name) is None]
    assert not missing, f"PREFLIGHT_SCRIPT references missing modules: {missing}"
