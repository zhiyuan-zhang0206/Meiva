# meiva:note
# The retired configuration plane may only shrink.
#
# Run: `.venv/bin/python scripts/lint/config_plane.py [--write-baseline]`; also the
# `lint-config-plane` pre-commit hook. A process gets its inputs from the owner of each fact (a
# launch spec from its launcher, or the host SDK socket), never by booting a home's `.env`
# through `base.config`. The shared count ratchet (`scripts/lint/ratchets/count_ratchet.py`)
# caps each kind's total number of readers at the baseline's; a reader that goes away needs no
# baseline change.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md

from __future__ import annotations

import ast
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lint.ratchets.count_ratchet import (  # noqa: E402 - standalone script
    CountRatchet,
    is_test_path,
    run,
)

# meiva:note
# What counts as a reader of the old plane. `base-config-import` is any import of the package
# outside the package itself; `settings-from-environment` is a `<Name>Settings.from_environment`
# call; `env-file-boot` is a call that loads a home's `.env` or builds the boot owner over it;
# `dotenv-library` is a direct import of python-dotenv, which would bypass the other three;
# `env-file-read` is a direct `.env` path expression (a path join, Path/open call, or f-string)
# that would read a home's dotenv file without going through the retiring boot helper.
# Remaining baseline entries are live L2.2 readers (the retiring dotenv helpers and
# `base/cluster/derive.py:redis_password_from_env`), not definitions; `.env` deletion waits for
# L2.2.
KINDS = (
    "base-config-import",
    "settings-from-environment",
    "env-file-boot",
    "dotenv-library",
    "env-file-read",
)
_ENV_FILE_BOOT_CALLEES = frozenset(
    {
        "ConfigBoot",
        "boot_process_environment",
        "load_meiva_env",
        "enforce_cluster_env_authority",
        "environment_field_reader",
        "read_process_environment",
    }
)

# meiva:note
# The package being retired is the plane itself, not a reader of it; tests and `future/` plans
# follow production code and are not counted.
_EXCLUDED_PREFIXES = ("base/config/", "future/")


def governed(path: str) -> bool:
    return (
        path.endswith(".py") and not path.startswith(_EXCLUDED_PREFIXES) and not is_test_path(path)
    )


def _is_base_config(module: str) -> bool:
    return module == "base.config" or module.startswith("base.config.")


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _module_kind(module: str) -> str | None:
    if _is_base_config(module):
        return "base-config-import"
    if module == "dotenv" or module.startswith("dotenv."):
        return "dotenv-library"
    return None


def _import_kinds(node: ast.Import | ast.ImportFrom) -> Iterator[str]:
    if isinstance(node, ast.Import):
        yield from (k for a in node.names if (k := _module_kind(a.name)) is not None)
        return
    if node.level != 0:
        return
    module = node.module or ""
    if module == "base" and any(alias.name == "config" for alias in node.names):
        yield "base-config-import"
    elif (kind := _module_kind(module)) is not None:
        yield kind


def _call_kind(node: ast.Call) -> str | None:
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "from_environment"
        and isinstance(func.value, ast.Name)
        and func.value.id.endswith("Settings")
    ):
        return "settings-from-environment"
    if _callee_name(func) in _ENV_FILE_BOOT_CALLEES:
        return "env-file-boot"
    return None


_ENV_PATH_CALLS = frozenset(
    {
        "Path",
        "PurePath",
        "PosixPath",
        "PurePosixPath",
        "WindowsPath",
        "PureWindowsPath",
        "open",
        "join",
        "joinpath",
        "with_name",
    }
)


def _env_path_text(value: str) -> bool:
    return value == ".env" or value.endswith(("/.env", "\\.env"))


def _assigned_env_names(tree: ast.AST) -> frozenset[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if (
            isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and _env_path_text(value.value)
        ):
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return frozenset(names)


def _env_literal(node: ast.expr, env_names: frozenset[str] = frozenset()) -> bool:
    if isinstance(node, ast.Name):
        return node.id in env_names
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _env_path_text(node.value)
    if isinstance(node, ast.JoinedStr):
        return any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and _env_path_text(part.value)
            for part in node.values
        )
    return False


def _contains_env_path(node: ast.expr, env_names: frozenset[str] = frozenset()) -> bool:
    if _env_literal(node, env_names):
        return True
    if isinstance(node, ast.BinOp):
        return _contains_env_path(node.left, env_names) or _contains_env_path(node.right, env_names)
    if isinstance(node, ast.Call):
        return any(_contains_env_path(arg, env_names) for arg in node.args) or any(
            _contains_env_path(keyword.value, env_names) for keyword in node.keywords
        )
    return False


class _EnvFileReadVisitor(ast.NodeVisitor):
    def __init__(self, env_names: frozenset[str] = frozenset()) -> None:
        self.count = 0
        self.env_names = env_names

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, (ast.Div, ast.Add)) and _contains_env_path(node, self.env_names):
            self.count += 1
            return
        self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        if _env_literal(node, self.env_names):
            self.count += 1
            return
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if _callee_name(node.func) in _ENV_PATH_CALLS and any(
            _contains_env_path(arg, self.env_names) for arg in node.args
        ):
            self.count += 1
            return
        self.generic_visit(node)


def _env_file_reads(source: str) -> int:
    tree = ast.parse(source)
    visitor = _EnvFileReadVisitor(_assigned_env_names(tree))
    visitor.visit(tree)
    return visitor.count


def findings_in_source(source: str) -> Counter[str]:
    """The plane readers in one module's source, counted by kind."""
    counts: Counter[str] = Counter()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import | ast.ImportFrom):
            counts.update(_import_kinds(node))
        elif isinstance(node, ast.Call) and (kind := _call_kind(node)) is not None:
            counts[kind] += 1
    if (reads := _env_file_reads(source)) > 0:
        counts["env-file-read"] += reads
    return counts


def _count(_path: str, source: str) -> Counter[str]:
    return findings_in_source(source)


RATCHET = CountRatchet(
    name="config-plane",
    script="scripts/lint/config_plane.py",
    baseline="scripts/lint/baseline/config_plane.json",
    kinds=KINDS,
    unit="reader",
    governed=governed,
    count=_count,
    remedy=(
        "Take the value from its owner instead: a launch spec from the process's launcher or a "
        "host SDK socket query (docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md)."
    ),
)


def main(argv: list[str], *, repo_root: Path | None = None, base_ref: str | None = None) -> int:
    root = REPO_ROOT if repo_root is None else repo_root
    return run(RATCHET, argv, repo_root=root, base_ref=base_ref)


if __name__ == "__main__":
    import os

    sys.exit(main(sys.argv[1:], base_ref=os.environ.get("LINT_STRUCTURE_BASELINE_BASE")))
