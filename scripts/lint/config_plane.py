# meiva:note
# The retired configuration plane may only shrink.
#
# Run: `.venv/bin/python scripts/lint/config_plane.py [--write-baseline]`; also the
# `lint-config-plane` pre-commit hook. A process gets its inputs from the owner of each fact (a
# launch spec from its launcher, or the host SDK socket), never by booting a home's `.env`
# through `base.config`. Every remaining reader is frozen in the baseline as `kind -> path ->
# count`. The tree must match the baseline exactly, and the baseline may not grow against the
# comparison commit's baseline: no kind's total and no recorded path's count may rise.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md

from __future__ import annotations

import ast
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

BASELINE = "scripts/lint/baseline/config_plane.json"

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
    if not path.endswith(".py") or path.startswith(_EXCLUDED_PREFIXES):
        return False
    parts = path.split("/")
    name = parts[-1]
    if "tests" in parts[:-1] or name == "conftest.py":
        return False
    return not (name.startswith("test_") or name.endswith("_test.py"))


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


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 — local git query, no shell
        ["git", *args], cwd=repo_root, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def measure(repo_root: Path) -> dict[str, dict[str, int]]:
    """`kind -> path -> count` over the tracked governed files of the working tree."""
    measured: dict[str, dict[str, int]] = {kind: {} for kind in KINDS}
    for path in sorted(
        _git(repo_root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    ):
        if not path or not governed(path) or not (repo_root / path).is_file():
            continue
        source = (repo_root / path).read_text(encoding="utf-8")
        for kind, count in findings_in_source(source).items():
            measured[kind][path] = count
    return measured


def parse_baseline(text: str, where: str) -> dict[str, dict[str, int]]:
    raw: object = json.loads(text)  # pyright: ignore[reportAny]
    table: dict[object, object] = dict(raw.items()) if isinstance(raw, dict) else {}  # pyright: ignore[reportUnknownArgumentType]
    if set(table) != set(KINDS):
        raise ValueError(f"{where}: the baseline must name exactly the kinds {list(KINDS)}")
    parsed: dict[str, dict[str, int]] = {}
    for kind in KINDS:
        parsed[kind] = _parse_sites(table[kind], f"{where}: {kind}")
    return parsed


def _parse_sites(value: object, where: str) -> dict[str, int]:
    if not isinstance(value, dict):
        raise TypeError(f"{where} must map paths to positive counts")
    entries: dict[object, object] = dict(value.items())  # pyright: ignore[reportUnknownArgumentType]
    sites: dict[str, int] = {}
    for path, count in entries.items():
        if not isinstance(path, str) or not isinstance(count, int) or count <= 0:
            raise ValueError(f"{where} must map paths to positive counts")
        sites[path] = count
    return sites


def _render(measured: dict[str, dict[str, int]]) -> str:
    ordered = {kind: dict(sorted(measured[kind].items())) for kind in KINDS}
    return json.dumps(ordered, indent=2) + "\n"


def tree_problems(
    measured: dict[str, dict[str, int]], baseline: dict[str, dict[str, int]]
) -> list[str]:
    """The tree must equal the baseline: growth is a new reader, shrinkage is unrecorded."""
    problems: list[str] = []
    for kind in KINDS:
        for path in sorted(set(measured[kind]) | set(baseline[kind])):
            found, allowed = measured[kind].get(path, 0), baseline[kind].get(path, 0)
            if found > allowed:
                problems.append(
                    f"{path}: {found} {kind} reader(s), the baseline allows {allowed}. Take the "
                    "value from its owner instead: a launch spec from the process's launcher "
                    "or a host SDK socket query (docs/decisions/runtime/hosts/"
                    "2026-12-18-host-config-topology.md)."
                )
            elif found < allowed:
                problems.append(
                    f"{path}: {kind} shrank from {allowed} to {found}; record it with "
                    "`.venv/bin/python scripts/lint/config_plane.py --write-baseline`."
                )
    return problems


def growth_problems(
    baseline: dict[str, dict[str, int]], base: dict[str, dict[str, int]]
) -> list[str]:
    """The baseline may not grow against the comparison commit's: per kind and per path."""
    problems: list[str] = []
    for kind in KINDS:
        total, base_total = sum(baseline[kind].values()), sum(base[kind].values())
        if total > base_total:
            problems.append(
                f"baseline {kind}: {total} readers, the comparison commit allows {base_total}."
            )
        for path, count in sorted(baseline[kind].items()):
            if path in base[kind] and count > base[kind][path]:
                problems.append(f"baseline {kind}: {path} rose from {base[kind][path]} to {count}.")
    return problems


def _comparison_baseline(repo_root: Path, base_ref: str | None) -> dict[str, dict[str, int]] | None:
    commit = (
        _git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}")
        if base_ref is not None
        else _git(repo_root, "merge-base", "HEAD", "origin/main")
    ).strip()
    listed = _git(repo_root, "ls-tree", "--name-only", commit, "--", BASELINE).strip()
    if not listed:
        return None
    return parse_baseline(_git(repo_root, "show", f"{commit}:{BASELINE}"), f"{commit}:{BASELINE}")


def main(argv: list[str], *, repo_root: Path | None = None, base_ref: str | None = None) -> int:
    root = REPO_ROOT if repo_root is None else repo_root
    unknown = [argument for argument in argv if argument != "--write-baseline"]
    if unknown:
        print(
            f"error: unexpected arguments {unknown}; the lint scans the whole tree", file=sys.stderr
        )
        return 2
    measured = measure(root)
    path = root / BASELINE
    if "--write-baseline" in argv:
        _ = path.write_text(_render(measured), encoding="utf-8")
    baseline = parse_baseline(path.read_text(encoding="utf-8"), BASELINE)
    problems = tree_problems(measured, baseline)
    base = _comparison_baseline(root, base_ref)
    if base is not None:
        problems.extend(growth_problems(baseline, base))
    for problem in problems:
        print(f"config-plane: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    import os

    sys.exit(main(sys.argv[1:], base_ref=os.environ.get("LINT_STRUCTURE_BASELINE_BASE")))
