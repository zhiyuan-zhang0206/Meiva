from __future__ import annotations

import ast
import importlib.util

from mmhr.host_deploy.node_deploy import preflight_script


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
    script = preflight_script("mmhr")
    modules = _imported_modules(script)
    meiva_modules = [name for name in modules if name.startswith("mmhr.")]
    assert meiva_modules, f"no mmhr imports found in the script: {modules!r}"
    missing = [name for name in modules if importlib.util.find_spec(name) is None]
    assert not missing, f"the script references missing modules: {missing}"
    assert [name.replace("mmhr", "meiva_meta_harness") for name in modules] == _imported_modules(
        preflight_script("meiva_meta_harness")
    )
