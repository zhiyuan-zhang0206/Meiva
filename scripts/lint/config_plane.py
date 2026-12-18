# meiva:note
# The retired configuration plane may only shrink.
#
# Run: `.venv/bin/python scripts/lint/config_plane.py [--write-baseline]`; also the
# `lint-config-plane` pre-commit hook. A process gets its inputs from the owner of each fact (a
# launch spec from its launcher, or the host SDK socket), never by booting a home's `.env`
# through `base.config`. Every remaining reader is frozen in the baseline as `kind -> path ->
# count` by the shared count ratchet (`scripts/lint/ratchets/count_ratchet.py`), which pins each
# site: no kind's total and no recorded path's count may rise.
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
# `dotenv-library` is a direct import of python-dotenv, which would bypass the other three.
KINDS = (
    "base-config-import",
    "settings-from-environment",
    "env-file-boot",
    "dotenv-library",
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


def findings_in_source(source: str) -> Counter[str]:
    """The plane readers in one module's source, counted by kind."""
    counts: Counter[str] = Counter()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import | ast.ImportFrom):
            counts.update(_import_kinds(node))
        elif isinstance(node, ast.Call) and (kind := _call_kind(node)) is not None:
            counts[kind] += 1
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
    pin_sites=True,
)


def main(argv: list[str], *, repo_root: Path | None = None, base_ref: str | None = None) -> int:
    root = REPO_ROOT if repo_root is None else repo_root
    return run(RATCHET, argv, repo_root=root, base_ref=base_ref)


if __name__ == "__main__":
    import os

    sys.exit(main(sys.argv[1:], base_ref=os.environ.get("LINT_STRUCTURE_BASELINE_BASE")))
