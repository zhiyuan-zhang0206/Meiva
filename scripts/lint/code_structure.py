# meiva:link docs/conventions/python-conventions.md
# meiva:link scripts/lint/docs/lint.md

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath

from radon.complexity import ComplexityVisitor

# meiva:note
# A standalone script: the repository root goes on the path before the first import of the
# repository's own packages.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

sys.path.insert(0, str(_REPO_ROOT))

from meiva_meta_harness.host.env.boot_actions import enter_scratch_home  # noqa: E402

if __name__ == "__main__":
    enter_scratch_home()

from scripts.lint.diagnostics import no_ambient_fallback  # noqa: E402
from scripts.rules.contracts import POLICY, PolicyLike, is_test_path  # noqa: E402
from scripts.rules.language import path_imports  # noqa: E402
from scripts.rules.meizel_adapter import (  # noqa: E402
    StructureToolError,
    TypeScanContext,
    changed_scope,
    framework_dirs,
    load_budgets,
    load_policy_allowances,
    load_type_scan_context,
    python_files,
    roles_at,
    select_packages,
    source_tree,
    split_only,
)
from scripts.rules.owners import decisions  # noqa: E402
from scripts.rules.state import ambient_state  # noqa: E402
from scripts.rules.state.ambient_state import allowlist as ambient_allowlist  # noqa: E402
from scripts.structure import locality  # noqa: E402
from scripts.structure.budgets import quality_budget  # noqa: E402

ROLES = roles_at(_REPO_ROOT)

__all__ = ["check_shallow_split", "is_shallow_split_filename", "main"]

_SHALLOW_SPLIT_PATTERN = re.compile(r"_part[0-9]+\.py$")
_SHALLOW_SPLIT_GUIDANCE = (
    "mechanical shallow-split filename '{name}' is forbidden — avoid mechanical "
    "_part[0-9].py or naked *_helpers.py splits. Instead, use one of 3 clean "
    "refactoring shapes: (1) Extract pure data contracts to contracts.py, "
    "(2) Extract strict Pure Core module, (3) Create a cohesive subpackage "
    "with a narrow meizel.toml exports door."
)


# meiva:note
# Whether filename matches *_part[0-9].py or naked helpers.py / _helpers.py.
def is_shallow_split_filename(filename: str) -> bool:
    if filename in {"helpers.py", "_helpers.py"}:
        return True
    return bool(_SHALLOW_SPLIT_PATTERN.search(filename))


# meiva:note
# Check whether a non-test file is a mechanical shallow split.
def check_shallow_split(rel_path: str) -> str | None:
    if is_test_path(rel_path):
        return None
    name = PurePosixPath(rel_path).name
    if is_shallow_split_filename(name):
        return f"{rel_path}:1: {_SHALLOW_SPLIT_GUIDANCE.format(name=name)}"
    return None


_MEASURED_SECTIONS = (*locality.SECTIONS, path_imports.SECTION, ambient_state.SECTION)

# AST rules track the application packages; budgets also cover tooling/tests.
_SCAN_DIRS = framework_dirs(ROLES)
_AST_DIRS = select_packages(
    ROLES, "application", "standalone", "templates"
)  # _SCAN_DIRS plus schedules/, which only Rule 9 governs
_STRUCTURE_DIRS = select_packages(ROLES, "application", "standalone", "tests", "tooling")


# meiva:note
# Whether each exempted module still exists, asked once here: the rule answers from a value.
def existing_files(repo_root: Path, table: decisions.Table) -> set[str]:
    paths = {path for decision in table.values() for path in decision.allowed}
    return {path for path in paths if (repo_root / path).is_file()}


def _scan_file(tree: ast.Module, rel_path: str, table: decisions.Table) -> list[tuple[int, str]]:
    """Return AST violations as [(lineno, message), ...]."""
    if is_test_path(rel_path):
        return []  # tests are outside the AST rules (module docstring)
    out: list[tuple[int, str]] = []
    out.extend(decisions.allowlist_errors(tree, rel_path, _SCAN_DIRS, table))
    out.extend(no_ambient_fallback.violations(tree, rel_path))
    return out


# meiva:note
# Collect errors for any non-test files using forbidden shallow-split filename conventions.
def _shallow_split_errors(paths: Iterable[Path], repo_root: Path) -> list[str]:
    errors: list[str] = []
    for path in sorted(paths):
        try:
            rel = path.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        err = check_shallow_split(rel)
        if err is not None:
            errors.append(err)
    return errors


def _in_scan_scope(rel_path: str) -> bool:
    return any(rel_path == d or rel_path.startswith(f"{d}/") for d in _SCAN_DIRS)


def _iter_py_files(roots: list[Path], repo_root: Path) -> list[Path]:
    return python_files(source_tree(repo_root), roots)


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — local git query, no shell
        ["git", "-C", str(repo_root), *args], capture_output=True, text=True, check=False
    )


# meiva:note
# The paths the comparison commit has seen change, staged and unstaged alike: the file band below the
# ceiling names a file only when this run has a reason to talk about it, so a full-repository gate
# stays silent about files the change never touches.
def _changed_paths(repo_root: Path, base: str) -> frozenset[str]:
    listing = _git(repo_root, "diff", "--name-only", "--no-renames", base)
    if listing.returncode != 0:
        raise StructureToolError(
            f"cannot list changed paths against {base}: {listing.stderr.strip()}"
        )
    return frozenset(line for line in listing.stdout.splitlines() if line)


def _comparison_base(
    repo_root: Path,
    explicit: str | None,
    *,
    env_base: str | None = None,
    use_env_base: bool = True,
) -> str:
    """Resolve an explicit snapshot or the actual merge base with origin/main."""
    env_ref = (
        env_base
        if env_base is not None
        else (os.environ.get("LINT_STRUCTURE_BASELINE_BASE") if use_env_base else None)
    )
    ref = explicit if explicit is not None else env_ref
    if ref is not None:
        result = _git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
        if result.returncode:
            source = "comparison_base" if explicit is not None else "LINT_STRUCTURE_BASELINE_BASE"
            raise ValueError(f"{source}={ref!r} cannot resolve to a commit")
    else:
        result = _git(repo_root, "merge-base", "--", "HEAD", "origin/main")
        result.check_returncode()
    return result.stdout.strip()


def _ast_rule_files(argv: list[str], repo_root: Path) -> set[Path]:
    # Preserve the AST rules' original resolved-target scope, including aliases.
    targets = [Path(a).resolve() for a in argv] if argv else [repo_root / d for d in _AST_DIRS]
    return set(_iter_py_files(targets, repo_root))


def _collect_locality(
    tree: ast.Module,
    rel: str,
    sites: dict[str, locality.Sites],
    scopes: path_imports.Scopes,
    table: decisions.Table,
) -> None:
    for kind, found in locality.measure(tree, rel, _SCAN_DIRS, table).items():
        sites[kind].update(found)
    sites[path_imports.SECTION].update(path_imports.measure(tree, rel, scopes))


@dataclass(frozen=True)
class _TypeContext:
    context: TypeScanContext
    scopes: path_imports.Scopes

    def in_scope(self, path: Path, rel: str) -> bool:
        return self.context.in_scope(path, rel)

    def errors(self, rel: str, tree: ast.Module) -> list[str]:
        tc_errors, facts = self.context.scan(rel, tree)
        return tc_errors + decisions.import_errors(facts) + decisions.access_errors(rel, tree)


def _load_type_context(
    argv: list[str], repo_root: Path, *, policy: PolicyLike
) -> tuple[_TypeContext | None, list[str]]:
    context, problems = load_type_scan_context(
        argv, repo_root, iter_py_files=_iter_py_files, policy=policy
    )
    if context is None:
        return None, problems
    return _TypeContext(context=context, scopes=path_imports.Scopes.of(context.policy)), []


def _governed(
    path: Path,
    rel: str,
    ast_files: set[Path],
    type_ctx: _TypeContext,
    ambient_config: ambient_state.Config,
) -> tuple[bool, bool, bool]:
    """(Rules 1, 3-6; Rule 9) govern this file: Rule 9 also reaches schedules/."""
    in_ast = path in ast_files
    return (
        in_ast and _in_scan_scope(rel),
        in_ast and ambient_state.in_scope(rel, ambient_config),
        type_ctx.in_scope(path, rel),
    )


# meiva:note
# What one run admits: the tracked snapshot plus every file it reads off the working tree. A file
# written but not yet committed is present here, as it was for the disk probe this replaced.
def _admitted_files(context: TypeScanContext, repo_root: Path, paths: set[Path]) -> set[str]:
    admitted = set(context.universe_files)
    for path in paths:
        if path.is_relative_to(repo_root):
            admitted.add(path.relative_to(repo_root).as_posix())
    return admitted


def _check_ast_and_quality(
    argv: list[str],
    files: set[Path],
    *,
    repo_root: Path,
    policy: PolicyLike,
    table: decisions.Table,
    ambient_config: ambient_state.Config,
    parse_ast: Callable[..., ast.Module],
    measure_quality: Callable[[ast.AST, str], dict[str, dict[str, int]]],
) -> list[str]:
    type_ctx, type_problems = _load_type_context(argv, repo_root, policy=policy)
    if type_ctx is None:
        return type_problems
    ast_files = _ast_rule_files(argv, repo_root)
    ambient_tree = ambient_state.Tree(
        _admitted_files(type_ctx.context, repo_root, files | ast_files | type_ctx.context.files),
        type_ctx.context.load_text,
        type_ctx.context.universe_dirs,
    )
    measurements: dict[str, dict[str, int]] = {kind: {} for kind in quality_budget.QUALITY_SECTIONS}
    sites: dict[str, locality.Sites] = {kind: {} for kind in _MEASURED_SECTIONS}
    errors = _shallow_split_errors(files | ast_files | type_ctx.context.files, repo_root)
    for path in sorted(files | ast_files | type_ctx.context.files):
        try:
            rel = path.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        ast_rules, ambient, type_rules = _governed(path, rel, ast_files, type_ctx, ambient_config)
        if not any((path in files, ast_rules, ambient, type_rules)):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        tree = parse_ast(text, filename=rel)
        if type_rules:
            errors.extend(type_ctx.errors(rel, tree))
        if ast_rules:
            errors.extend(
                f"{rel}:{line}: {message}" for line, message in _scan_file(tree, rel, table)
            )
            _collect_locality(tree, rel, sites, type_ctx.scopes, table)
        if ambient:
            errors.extend(ambient_state.collect(tree, rel, ambient_tree, sites, ambient_config))
        if path in files:
            for kind, values in measure_quality(tree, rel).items():
                measurements[kind].update(values)
    errors.extend(quality_budget.quality_errors(measurements))
    errors.extend(locality.site_errors(sites, table))
    errors.extend(decisions.missing_allowlist_errors(existing_files(repo_root, table), table))
    errors.extend(ambient_state.missing_allowlist_errors(ambient_tree, allow=ambient_config.allow))
    return errors


def _changed_targets(only: list[str] | None, repo_root: Path) -> list[str]:
    """The `--only` changed files as explicit targets; none (the full scan) when the tooling changed."""
    scope = changed_scope(source_tree(repo_root), only)
    return [] if scope is None else [str(repo_root / rel) for rel in sorted(scope)]


def _parse_args(argv: list[str], repo_root: Path) -> tuple[list[str], bool]:
    argv, only = split_only(argv)
    targets = [*argv, *_changed_targets(only, repo_root)]
    return targets, only == [] and not targets


def _budget_scopes(argv: list[str], repo_root: Path) -> tuple[list[Path], list[Path]]:
    """Explicit paths share one scope; a full run counts directories across the repo."""
    if argv:
        # Keep tracked symlinks lexical: count their names without following targets.
        selected = [Path(os.path.abspath(a)) for a in argv]  # noqa: PTH100 — normalize without following symlinks
        return selected, selected
    return [repo_root / directory for directory in _STRUCTURE_DIRS], [repo_root]


# meiva:note
# Run the gate for CLI arguments against an explicit checkout and comparison commit. The entry
# passes `sys.argv[1:]`; target paths retain cwd-relative CLI semantics. The comparison commit picks
# the changed files the size warnings name. It defaults to
# LINT_STRUCTURE_BASELINE_BASE, then the merge base of HEAD and origin/main. Diagnostics use
# stdout/stderr and the return value is the CLI exit status.
def main(
    argv: list[str],
    *,
    repo_root: Path | None = None,
    comparison_base: str | None = None,
    env_base: str | None = None,
    use_env_base: bool = True,
    parse_ast: Callable[..., ast.Module],
    measure_quality: Callable[[ast.AST, str], dict[str, dict[str, int]]] | None = None,
) -> int:
    repo_root = repo_root.resolve() if repo_root is not None else _REPO_ROOT
    if measure_quality is None:
        measure_quality = partial(
            quality_budget.measure_quality, visitor_from_ast=ComplexityVisitor.from_ast
        )
    argv, nothing_changed = _parse_args(argv, repo_root)
    if nothing_changed:
        return 0
    missing = [arg for arg in argv if not os.path.lexists(arg)]
    if missing:
        print(f"error: target path(s) not found: {', '.join(missing)}", file=sys.stderr)
        return 1
    targets, directory_targets = _budget_scopes(argv, repo_root)
    # meiva:note
    # Rule 5's table, read once per run from the checkout being judged: the decisions a policy
    # declares and the exemptions it grants are values, so `scripts.rules.owners.decisions` opens
    # nothing and a synthetic root is judged by its own policy.
    # meiva:note
    # Rule 9's closed lists, read once per run beside Rule 5's table and for the same reason: the
    # lists are a value the rule takes, so `scripts.rules.state.ambient_state` opens nothing and a
    # synthetic root is judged by its own policy.
    try:
        policy = load_policy_allowances(repo_root)
        table = decisions.decision_table(policy)
        ambient_config = ambient_state.Config(
            scope=_AST_DIRS, allow=ambient_allowlist.from_policy(policy)
        )
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"{POLICY}: invalid policy: {exc}", file=sys.stderr)
        return 1
    try:
        base = _comparison_base(
            repo_root,
            comparison_base,
            env_base=env_base,
            use_env_base=use_env_base,
        )
        changed = _changed_paths(repo_root, base)
    except (StructureToolError, OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"cannot establish the comparison commit: {exc}")
        return 1
    errors: list[str] = []
    try:
        budgets = load_budgets(
            targets, directory_targets, repo_root, _STRUCTURE_DIRS, changed=changed
        )
    except (StructureToolError, OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"cannot read tracked directory structure: {exc}", file=sys.stderr)
        return 1
    errors.extend(budgets.violations)
    for warning in budgets.warnings:
        print(warning)
    errors.extend(
        _check_ast_and_quality(
            argv,
            budgets.files,
            repo_root=repo_root,
            policy=policy,
            table=table,
            ambient_config=ambient_config,
            parse_ast=parse_ast,
            measure_quality=measure_quality,
        )
    )
    for error in errors:
        print(error)
    if errors:
        print(
            f"\n{len(errors)} hard violation(s). These rules keep the import graph acyclic and "
            f"every shared fact owned once, so each violation is a boundary that will be crossed "
            f"again until the side it is on is fixed: move the code to the side the rule allows, "
            f"or declare the edge in the meizel.toml of the directory where the two sides meet. "
            f"See scripts/lint/docs/lint.md and "
            f"docs/conventions/architecture/code-placement-and-purity.md.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], parse_ast=ast.parse))
