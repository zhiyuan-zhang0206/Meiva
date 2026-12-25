"""Single adapter boundary between `scripts/` (plus `tests/ci/`) and the `meizel` CLI.

Dispatches policy, budget, and Python facts commands directly to the prebuilt `meizel-rs` binary
when available (falling back cleanly to `python -m meizel`), and re-exports the cohesive helpers
from `meizel_payloads.py`, `source_tree.py`, and `untracked_scan.py` so external callers keep one
import door — see `scripts/docs/meizel-adapter.md`.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from scripts.rules.checkout_values import (
    ROLE_NAMES,
    Roles,
    StructureToolError,
    framework_dirs,
    parse_roles,
    pytest_test_hosts,
    select_packages,
)
from scripts.rules.contracts import POLICY, ImportFact, PolicyLike, is_test_path
from scripts.rules.meizel_payloads import (
    BudgetReport,
    PolicyTable,
    budget_report_from_payload,
    decode_json_object,
    parse_facts,
    policy_from_payload,
)
from scripts.rules.path_values import (
    decode_source,
    is_mapping,
    is_object_list,
    tracked_children,
)
from scripts.rules.source_tree import (
    SourceTree,
    admission,
    changed_scope,
    is_repo_test_file,
    python_files,
    read_utf8_text,
    resolve_targets,
    restrict,
    roles_at,
    scan_roots,
    source_tree,
    split_only,
    tracked_files,
)
from scripts.rules.untracked_scan import (
    type_checking_in_scope,
    untracked_import_facts,
    untracked_tc_errors,
)

__all__ = [
    "POLICY",
    "ROLE_NAMES",
    "BudgetReport",
    "Roles",
    "SourceTree",
    "StructureToolError",
    "TypeScanContext",
    "admission",
    "budget_files",
    "changed_scope",
    "check_budgets",
    "decode_source",
    "framework_dirs",
    "is_mapping",
    "is_object_list",
    "is_repo_test_file",
    "is_test_path",
    "load_budgets",
    "load_policy_allowances",
    "load_type_scan_context",
    "parse_policy",
    "parse_roles",
    "pytest_test_hosts",
    "python_files",
    "read_utf8_text",
    "resolve_meizel_command",
    "resolve_targets",
    "restrict",
    "roles_at",
    "run_meizel",
    "scan_roots",
    "select_packages",
    "source_tree",
    "split_only",
    "tracked_children",
    "tracked_files",
]

_RUST_BINARY_NAME = "meizel-rs"


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def resolve_meizel_command(
    *,
    executable: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Resolve the `meizel-rs` fast path command, falling back to `[executable, "-m", "meizel"]`.

    Honors `MEIZEL_ENGINE=python` and `MEIZEL_RS_BIN`; when `MEIZEL_ENGINE` is unset, `"auto"`,
    or `"rust"`, prefers `MEIZEL_RS_BIN` (if set) or `meizel-rs` beside `executable`.
    """
    python_bin = executable or sys.executable
    env = os.environ if environ is None else environ
    engine = (env.get("MEIZEL_ENGINE") or "auto").strip().lower()
    python_fallback = [python_bin, "-m", "meizel"]
    if engine == "python" or engine not in {"auto", "rust"}:
        return python_fallback
    explicit = (env.get("MEIZEL_RS_BIN") or "").strip()
    if explicit:
        explicit_path = Path(explicit)
        return [str(explicit_path)] if _is_executable(explicit_path) else python_fallback
    sibling = Path(python_bin).parent / _RUST_BINARY_NAME
    return [str(sibling)] if _is_executable(sibling) else python_fallback


def run_meizel(
    repo_root: Path,
    *args: str,
    environ: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute the resolved `meizel-rs` or `python -m meizel` command against `repo_root`."""
    command = resolve_meizel_command(environ=environ)
    return subprocess.run(  # noqa: S603 — invokes resolved meizel-rs or own Python interpreter
        [*command, "--repo", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _cli_error(result: subprocess.CompletedProcess[str], label: str) -> str:
    return result.stderr.strip() or result.stdout.strip() or f"{label} exited {result.returncode}"


def parse_policy(text: str) -> tuple[PolicyLike, list[str]]:
    """Parse and validate `meizel.policy.toml` text via `meizel policy show --json`."""
    with tempfile.TemporaryDirectory() as tmp:
        _ = (Path(tmp) / POLICY).write_text(text, encoding="utf-8")
        result = run_meizel(Path(tmp), "policy", "show", "--json")
    if result.returncode == 0:
        return policy_from_payload(decode_json_object(result.stdout, "meizel policy show")), []
    if result.returncode == 2:
        return PolicyTable(), [_cli_error(result, "meizel policy show").removeprefix(f"{POLICY}: ")]
    raise StructureToolError(_cli_error(result, "meizel policy show"))


def load_policy_allowances(repo_root: Path) -> PolicyLike:
    """Load `repo_root/meizel.policy.toml` via `meizel policy show --json`."""
    result = run_meizel(repo_root, "policy", "show", "--json")
    if result.returncode == 0:
        return policy_from_payload(decode_json_object(result.stdout, "meizel policy show"))
    if result.returncode == 2:
        raise ValueError(_cli_error(result, "meizel policy show"))
    raise StructureToolError(_cli_error(result, "meizel policy show"))


def load_budgets(
    targets: list[Path],
    directory_targets: list[Path],
    repo_root: Path,
    structure_dirs: tuple[str, ...],
    *,
    changed: Collection[str] = frozenset(),
) -> BudgetReport:
    """Run `meizel budgets check --json` once and return judged files, violations, and warnings."""
    args = ["budgets", "check"]
    if directory_targets == targets:
        args.extend(str(target) for target in targets)
    elif directory_targets != [repo_root]:
        raise StructureToolError("budget target scope mismatch")
    for directory in structure_dirs:
        args.extend(("--structure-dir", directory))
    args.append("--json")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=True) as changed_file:
        if changed:
            _ = changed_file.write("\n".join(sorted(changed)) + "\n")
            changed_file.flush()
            args.extend(("--changed-files", changed_file.name))
        result = run_meizel(repo_root, *args)
    if result.returncode not in (0, 1):
        raise StructureToolError(_cli_error(result, "meizel budgets check"))
    return budget_report_from_payload(
        decode_json_object(result.stdout, "meizel budgets check"), repo_root
    )


def budget_files(
    targets: list[Path], repo_root: Path, structure_dirs: tuple[str, ...]
) -> set[Path]:
    """Python files governed by the line budget under `targets`."""
    return load_budgets(targets, targets, repo_root, structure_dirs).files


def check_budgets(
    targets: list[Path],
    directory_targets: list[Path],
    repo_root: Path,
    structure_dirs: tuple[str, ...],
    *,
    changed: Collection[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Evaluate file-line and directory-entry budgets via `meizel budgets check --json`."""
    report = load_budgets(targets, directory_targets, repo_root, structure_dirs, changed=changed)
    return report.violations, report.warnings


@dataclass(frozen=True)
class TypeScanContext:
    """Adapter around `meizel facts --lang python --json` for `TYPE_CHECKING` and import facts."""

    _repo_root: Path
    policy: PolicyLike
    universe_files: frozenset[str]
    universe_dirs: frozenset[str]
    _admitted_files: frozenset[str]
    _scanned_files: frozenset[str]
    _facts_by_src: Mapping[str, tuple[ImportFact, ...]]
    _tc_errors_by_path: Mapping[str, tuple[str, ...]]
    _allowed: frozenset[str]
    _packages: tuple[str, ...]
    files: set[Path]

    def load_text(self, rel: str) -> str | None:
        return read_utf8_text(source_tree(self._repo_root), self._repo_root / rel)

    def in_scope(self, path: Path, rel: str) -> bool:
        return path in self.files and type_checking_in_scope(rel, self._packages)

    def scan(self, rel: str, tree: ast.Module) -> tuple[list[str], list[ImportFact]]:
        if rel in self._scanned_files:
            return list(self._tc_errors_by_path.get(rel, ())), list(self._facts_by_src.get(rel, ()))
        # Untracked working-tree `.py` fallback: `meizel facts` indexes git-tracked paths only.
        return (
            untracked_tc_errors(rel, tree, self._allowed, self._packages),
            untracked_import_facts(rel, tree, self._admitted_files),
        )


def _facts_targets(
    argv: list[str], repo_root: Path, universe_files: frozenset[str], universe_dirs: frozenset[str]
) -> list[str]:
    targets: list[str] = []
    for arg in argv:
        try:
            rel = Path(arg).resolve().relative_to(repo_root).as_posix()
        except ValueError:
            continue
        if rel == ".":
            return []
        if rel in universe_files or rel in universe_dirs:
            targets.append(rel)
    return sorted(set(targets))


def _ancestor_dirs(paths: Iterable[str]) -> frozenset[str]:
    dirs: set[str] = {""}
    for path in paths:
        parent = path.rpartition("/")[0]
        while parent and parent not in dirs:
            dirs.add(parent)
            parent = parent.rpartition("/")[0]
    return frozenset(dirs)


def load_type_scan_context(
    argv: list[str],
    repo_root: Path,
    *,
    iter_py_files: Callable[[list[Path], Path], list[Path]],
    policy: PolicyLike | None = None,
) -> tuple[TypeScanContext | None, list[str]]:
    """Load `meizel facts --lang python --json` and tracked universe metadata for one checkout."""
    universe_files = frozenset(tracked_files(repo_root, regular=True))
    universe_dirs = _ancestor_dirs(universe_files)
    targets = _facts_targets(argv, repo_root, universe_files, universe_dirs) if argv else []
    result = run_meizel(repo_root, "facts", "--lang", "python", "--json", *targets)
    if result.returncode == 2:
        return None, [line for line in _cli_error(result, "meizel facts").splitlines() if line]
    if result.returncode != 0:
        raise StructureToolError(_cli_error(result, "meizel facts"))
    scanned, type_packages, allowed, facts_by_src, tc_by_path = parse_facts(
        decode_json_object(result.stdout, "meizel facts")
    )
    roots = (
        [Path(arg).resolve() for arg in argv]
        if argv
        else [repo_root / d for d in type_packages] + [repo_root / "conftest.py"]
    )
    files = set(iter_py_files(roots, repo_root))
    admitted = universe_files | {
        p.relative_to(repo_root).as_posix() for p in files if p.is_relative_to(repo_root)
    }
    return (
        TypeScanContext(
            _repo_root=repo_root,
            policy=policy if policy is not None else load_policy_allowances(repo_root),
            universe_files=universe_files,
            universe_dirs=universe_dirs,
            _admitted_files=admitted,
            _scanned_files=scanned,
            _facts_by_src=facts_by_src,
            _tc_errors_by_path=tc_by_path,
            _allowed=allowed,
            _packages=type_packages,
            files=files,
        ),
        [],
    )
