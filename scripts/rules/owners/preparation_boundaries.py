import ast
from collections.abc import Callable, Iterable, Iterator

from meizel.api import Fact, FactKind, lint_common

_PREPARATION = "agent/preparation/"
_PLUGINS = "meiva_builtins/plugins/"
_NATIVE_DEPS = (
    "agent/graph/",
    "agent/runtime/native/",
    "agent/hooks/",
    "agent/checkpoint.py",
    "agent/state.py",
    "base/agents/context/external_attachment/plugin_state_codec.py",
    "base/agents/context/external_attachment/state_schema.py",
    "services/",
    "langgraph/",
)


def _native_dependency(path: str) -> bool:
    return path.startswith(_NATIVE_DEPS) or (
        path.startswith(_PLUGINS) and path.endswith("/agent_runtime.py")
    )


def _eager_lines(node: ast.AST) -> Iterator[int]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield from range(node.lineno, (node.end_lineno or node.lineno) + 1)
    for child in ast.iter_child_nodes(node):
        yield from _eager_lines(child)


def _langgraph_lines(tree: ast.Module) -> set[int]:
    return {
        node.lineno
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.Import)
            and any(alias.name.split(".")[0] == "langgraph" for alias in node.names)
        )
        or (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and (node.module or "").split(".")[0] == "langgraph"
        )
    }


def _plugin_face(path: str) -> bool:
    if not path.startswith(_PLUGINS):
        return False
    relative = path.removeprefix(_PLUGINS).split("/")
    return len(relative) == 2 and relative[-1] in {
        "plugin.py",
        "default_config.py",
        "external_preparation.py",
    }


def _preparation_root(path: str) -> bool:
    return (
        path.endswith(".py")
        and not lint_common.is_test_path(path)
        and (path.startswith(_PREPARATION) or _plugin_face(path))
    )


def _preparation_imports(
    path: str,
    tree: ast.Module,
    scan: Callable[[str, ast.Module], Iterable[Fact]],
    *,
    deferred: bool,
) -> Iterator[tuple[int, str]]:
    eager = set(_eager_lines(tree))
    all_imports = path.startswith(_PREPARATION) or (deferred and path.startswith(_PLUGINS))
    for line in _langgraph_lines(tree):
        if all_imports or line in eager:
            yield line, "langgraph/"
    for fact in scan(path, tree):
        if fact.kind is FactKind.IMPORT and (all_imports or fact.line in eager):
            yield fact.line, fact.dst


# meiva:link base/packages/plugins/docs/runtime-contributions.md
def preparation_import_errors(
    files: Iterable[str],
    *,
    read: Callable[[str], str],
    scan: Callable[[str, ast.Module], Iterable[Fact]],
) -> list[str]:
    pending = sorted(
        (path, path.startswith(_PREPARATION) or path.endswith("/external_preparation.py"))
        for path in files
        if _preparation_root(path)
    )
    scanned: set[tuple[str, bool]] = set()
    errors: set[str] = set()
    while pending:
        path, deferred = pending.pop()
        if (path, deferred) in scanned:
            continue
        scanned.add((path, deferred))
        tree = ast.parse(read(path), filename=path)
        for line, target in _preparation_imports(path, tree, scan, deferred=deferred):
            if _native_dependency(target):
                errors.add(f"{path}:{line}: External preparation reaches {target.rstrip('/')}.")
            elif target.endswith(".py"):
                pending.append((target, deferred and path.startswith((_PREPARATION, _PLUGINS))))
    return sorted(errors)
