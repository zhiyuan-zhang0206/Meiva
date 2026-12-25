"""Single adapter boundary between `scripts/` (plus `tests/ci/`) and `meizel.api`.

Stdlib/git/TOML helpers that do not need `meizel`'s Python rule engine live here
locally so callers never import `meizel.api` directly. The remaining `meizel.api`
symbols imported below are the exact contract `meizel` Phase 3b must replace
with CLI JSON outputs (or retire) — see `scripts/docs/meizel-adapter.md`.
"""

from __future__ import annotations

import ast
import errno
import functools
import os
import stat
import subprocess
import sys
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TypeGuard

from meizel.api import (
    MeizelError,
    Sources,
    Universe,
    allowances,
    limits,
    load_manifests,
    load_policy,
    load_universe,
    scan_tree,
    type_checking_in_scope,
    type_checking_lines,
    type_checking_violations,
)
from meizel.api import (
    tracked_children as _meizel_tracked_children,
)

from scripts.rules.contracts import POLICY, ImportFact, PolicyLike, is_test_path, object_of

__all__ = [
    "POLICY",
    "ROLE_NAMES",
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
    "load_policy_allowances",
    "load_type_scan_context",
    "parse_policy",
    "parse_roles",
    "pytest_test_hosts",
    "python_files",
    "read_utf8_text",
    "resolve_targets",
    "restrict",
    "roles_at",
    "scan_roots",
    "select_packages",
    "source_tree",
    "split_only",
    "tracked_children",
    "tracked_files",
]

_MANIFEST = "meizel.toml"
_ROLES_KEY = "roles"
_ONLY_FLAG = "--only"
_BINARY_WINDOW = 8192
_ABSENT = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
_LINT_TOOLING = ("uv.lock", POLICY)

ROLE_NAMES = (
    "application",
    "standalone",
    "templates",
    "examples",
    "tooling",
    "tests",
    "frontend",
)
type Roles = Mapping[str, tuple[str, ...]]


class StructureToolError(RuntimeError):
    """Repository structure or git inspection failed."""


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_str_table(value: object) -> TypeGuard[dict[str, object]]:
    return _is_raw_dict(value) and all(isinstance(key, str) for key in value)


def _is_mapping_of_objects(value: object, /) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, Mapping)


def is_mapping(value: object, /) -> TypeGuard[Mapping[str, object]]:
    """Whether `value` is a mapping whose keys are all strings."""
    return _is_mapping_of_objects(value) and all(isinstance(key, str) for key in value)


def is_object_list(value: object, /) -> TypeGuard[list[object]]:
    """Whether `value` is a list, narrowed to `list[object]` for strict type checking."""
    return isinstance(value, list)


def _is_str_list(value: object) -> TypeGuard[list[str]]:
    return is_object_list(value) and all(isinstance(item, str) for item in value)


def decode_source(data: bytes) -> str | None:
    """Decode UTF-8 source text, returning None for binary or invalid UTF-8 bytes."""
    if b"\x00" in data[:_BINARY_WINDOW]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def is_repo_test_file(path: Path, repo_root: Path) -> bool:
    """Whether an absolute path sits inside a repository `test/` or `tests/` directory."""
    try:
        return is_test_path(path.relative_to(repo_root).as_posix())
    except ValueError:
        return False


def split_only(argv: list[str]) -> tuple[list[str], list[str] | None]:
    """Split `--only FILE...` off argv; an empty list means nothing changed."""
    if _ONLY_FLAG not in argv:
        return argv, None
    at = argv.index(_ONLY_FLAG)
    return argv[:at], argv[at + 1 :]


def restrict(paths: Iterable[Path], scope: frozenset[str] | None, repo_root: Path) -> list[Path]:
    """Keep all paths when `scope` is None, otherwise only those in `scope`."""
    if scope is None:
        return list(paths)
    selected: list[Path] = []
    for path in paths:
        try:
            name = path.relative_to(repo_root).as_posix()
        except ValueError:
            name = path.as_posix()
        if name in scope:
            selected.append(path)
    return selected


def _check_roles_table(table: object) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    if not _is_str_table(table):
        return {}, ["[roles] must be a table"]
    found: dict[str, tuple[str, ...]] = {}
    problems: list[str] = []
    owner: dict[str, str] = {}
    for role, value in table.items():
        if role not in ROLE_NAMES:
            problems.append(f"unknown role {role!r}; the roles are {', '.join(ROLE_NAMES)}")
            continue
        if not _is_str_list(value):
            problems.append(f"role {role!r} must be a list of strings")
            continue
        for name in value:
            if name in owner:
                problems.append(f"{name!r} is in role {owner[name]!r} and in {role!r}")
            _ = owner.setdefault(name, role)
        found[role] = tuple(dict.fromkeys(value))
    return found, problems


def parse_roles(text: str, *, label: str) -> dict[str, tuple[str, ...]]:
    """Parse and validate the `[roles]` table of a root `meizel.toml` document."""
    try:
        document = object_of(tomllib.loads, text)
    except tomllib.TOMLDecodeError as error:
        raise StructureToolError(f"{label}: cannot read the roles: {error}") from error
    if not is_mapping(document) or _ROLES_KEY not in document:
        raise StructureToolError(f"{label}: has no [roles] table")
    found, problems = _check_roles_table(document[_ROLES_KEY])
    if problems:
        raise StructureToolError(f"{label}: invalid [roles]: " + "; ".join(problems))
    return found


def roles_at(root: Path) -> Roles:
    """Read and parse `[roles]` from `root/meizel.toml`."""
    path = root / _MANIFEST
    try:
        text = path.read_bytes().decode("utf-8")
    except OSError as error:
        raise StructureToolError(f"{path}: cannot read the roles: {error}") from error
    return parse_roles(text, label=str(path))


def select_packages(declared: Roles, *role_names: str) -> tuple[str, ...]:
    """Select top-level package names for the requested validated roles."""
    unknown = [name for name in role_names if name not in ROLE_NAMES]
    if unknown:
        raise StructureToolError(
            f"unknown role(s) {unknown}; the roles are {', '.join(ROLE_NAMES)}"
        )
    return tuple(dict.fromkeys(pkg for name in role_names for pkg in declared.get(name, ())))


def framework_dirs(declared: Roles) -> tuple[str, ...]:
    """Return governed production directories (`application` and `standalone` roles)."""
    return select_packages(declared, "application", "standalone")


def _pytest_test_host(pattern: object) -> str:
    if not isinstance(pattern, str):
        raise TypeError("pytest testpaths entries must be strings")
    if pattern == "tests":
        return pattern
    host, separator, tail = pattern.partition("/")
    if (
        not separator
        or tail != "**/tests"
        or host in ("", ".", "..", "tests")
        or any(char in host for char in "*?[]\\")
    ):
        raise ValueError(f"unsupported pytest testpaths pattern: {pattern!r}")
    return host


def pytest_test_hosts(pyproject_text: str) -> tuple[str, ...]:
    """Extract pytest test host roots declared in `tool.pytest.ini_options.testpaths`."""
    document = tomllib.loads(pyproject_text)
    tool = document.get("tool")
    pytest_table = tool.get("pytest") if _is_str_table(tool) else None
    ini_options = pytest_table.get("ini_options") if _is_str_table(pytest_table) else None
    if not _is_str_table(ini_options) or "testpaths" not in ini_options:
        raise ValueError("pyproject.toml must configure tool.pytest.ini_options.testpaths")
    paths = ini_options["testpaths"]
    if not is_object_list(paths) or not paths:
        raise ValueError("pytest testpaths must be a nonempty list of directory patterns")
    hosts: list[str] = []
    for pattern in paths:
        host = _pytest_test_host(pattern)
        if host in hosts:
            raise ValueError(f"duplicate pytest test host: {host!r}")
        hosts.append(host)
    return tuple(hosts)


def _link_free(directory: str, root: str, links: dict[str, bool]) -> bool:
    chain: list[str] = []
    answer = links.get(directory)
    while answer is None:
        if directory == root:
            answer = True
            break
        parent = directory.rsplit("/", 1)[0]
        if parent == directory:
            answer = False
            break
        chain.append(directory)
        directory = parent
        answer = links.get(directory)
    for path in reversed(chain):
        answer = answer and not Path(path).is_symlink()
        links[path] = answer
    return answer


def _regular_paths(
    root: Path, names: list[str], *, lstat: Callable[[str], os.stat_result]
) -> list[str]:
    root_text = str(root).rstrip("/") or "/"
    links: dict[str, bool] = {}
    kept: list[str] = []
    for name in names:
        full = f"{root_text}/{name}"
        try:
            mode = lstat(full).st_mode
        except OSError as error:
            if error.errno not in _ABSENT:
                raise
            continue
        if not stat.S_ISREG(mode):
            continue
        if _link_free(full.rsplit("/", 1)[0], root_text, links):
            kept.append(name)
    return kept


def tracked_files(
    repo_root: Path,
    *,
    include_untracked: bool = False,
    regular: bool = False,
    lstat: Callable[[str], os.stat_result] = os.lstat,
) -> list[str]:
    """List git-tracked (and optionally unignored untracked) paths using NUL framing."""
    extra = ("--cached", "--others", "--exclude-standard") if include_untracked else ()
    result = subprocess.run(  # noqa: S603 — fixed git argv, no shell
        ["git", "-C", str(repo_root), "ls-files", "-z", *extra],
        capture_output=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        raise StructureToolError(
            f"git ls-files failed: {result.stderr.decode(errors='replace').strip()}"
        )
    names = [path.decode() for path in result.stdout.split(b"\0") if path]
    return _regular_paths(repo_root, names, lstat=lstat) if regular else names


@dataclass(frozen=True, slots=True)
class SourceTree:
    """Read-only filesystem and git listing view of a checkout."""

    root: Path
    is_file: Callable[[Path], bool]
    is_dir: Callable[[Path], bool]
    exists: Callable[[Path], bool]
    resolve: Callable[[Path], Path]
    lexists: Callable[[Path], bool]
    rglob: Callable[[Path, str], Iterable[Path]]
    read_bytes: Callable[[Path], bytes]
    tracked: Callable[..., list[str]]
    roles: Callable[[], Roles]


def source_tree(root: Path) -> SourceTree:
    """Bind `SourceTree` to the real filesystem and git checkout at `root`."""
    return SourceTree(
        root=root,
        is_file=Path.is_file,
        is_dir=Path.is_dir,
        exists=Path.exists,
        resolve=Path.resolve,
        lexists=os.path.lexists,
        rglob=Path.rglob,
        read_bytes=Path.read_bytes,
        tracked=partial(tracked_files, root),
        roles=partial(roles_at, root),
    )


def _exists(tree: SourceTree, path: Path) -> bool:
    return tree.is_file(path) or tree.is_dir(path)


def scan_roots(tree: SourceTree, dirs: Iterable[str]) -> list[Path]:
    """Resolve configured scan directories, failing loudly if any is missing."""
    roots = [tree.root / d for d in dirs]
    missing = [root.relative_to(tree.root).as_posix() for root in roots if not tree.is_dir(root)]
    if missing:
        raise FileNotFoundError(
            f"lint scan dir(s) not found under {tree.root}: {', '.join(missing)}"
        )
    return roots


def read_utf8_text(tree: SourceTree, path: Path) -> str | None:
    """Read UTF-8 source text from `tree`, returning None on I/O or decode failure."""
    try:
        data = tree.read_bytes(path)
    except OSError:
        return None
    return decode_source(data)


def _rel_or_abs(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _declared_tooling(tree: SourceTree) -> tuple[str, ...]:
    text = read_utf8_text(tree, tree.root / POLICY)
    if not text:
        return ()
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return ()
    lint_table = document.get("lint")
    tooling = lint_table.get("tooling") if _is_str_table(lint_table) else None
    if not _is_str_list(tooling) or not all(tooling):
        return ()
    return tuple(tooling)


def changed_scope(
    tree: SourceTree, only: list[str] | None, *, inputs: Iterable[str] = ()
) -> frozenset[str] | None:
    """Repo-relative paths a `--only` run judges; None widens to the full scan."""
    if only is None:
        return None
    missing = [arg for arg in only if not tree.lexists(tree.root / arg)]
    if missing:
        raise SystemExit(f"error: target path(s) not found: {', '.join(missing)}")
    changed = frozenset(_rel_or_abs((tree.root / arg).absolute(), tree.root) for arg in only)
    widening = (*_LINT_TOOLING, *_declared_tooling(tree), *inputs)
    if any(path.startswith(widening) and not is_test_path(path) for path in changed):
        return None
    return changed


class _Admission:
    """Reuse one git `ls-files` listing for the duration of a single lint run."""

    def __init__(self) -> None:
        self.active = False
        self.files: dict[Path, list[str]] = {}
        self.files_count = 0
        self.reads = 0
        self.reuses = 0

    def _reset(self) -> None:
        self.active = False
        self.files.clear()
        self.files_count = 0
        self.reads = 0
        self.reuses = 0

    def __enter__(self) -> _Admission:
        self._reset()
        self.active = True
        return self

    def __exit__(self, kind: object, value: object, traceback: object) -> None:
        if self.reads:
            print(
                "lint admission: "
                f"{self.files_count} files, {self.reads} read, {self.reuses} reused",
                file=sys.stderr,
            )
        self._reset()

    def scoped[**P](self, fn: Callable[P, int]) -> Callable[P, int]:
        @functools.wraps(fn)
        def run(*args: P.args, **kwargs: P.kwargs) -> int:
            with self:
                return fn(*args, **kwargs)

        return run


admission = _Admission()


def _source_files(tree: SourceTree) -> list[str] | None:
    if not _exists(tree, tree.root / ".git"):
        return None
    if not admission.active:
        return sorted(tree.tracked(include_untracked=True, regular=True))
    admitted = admission.files.get(tree.root)
    if admitted is not None:
        admission.reuses += 1
        return admitted
    admitted = sorted(tree.tracked(include_untracked=True, regular=True))
    admission.files[tree.root] = admitted
    admission.reads += 1
    admission.files_count += len(admitted)
    return admitted


def _resolved_target(tree: SourceTree, argument: str) -> Path:
    path = Path(argument)
    if not path.is_absolute():
        candidate = tree.root / path
        if _exists(tree, candidate):
            path = candidate
    return tree.resolve(path)


def _files_in_target(tree: SourceTree, target: Path, admitted: list[str] | None) -> list[str]:
    if tree.is_file(target):
        return [_rel_or_abs(target, tree.root)]
    if tree.is_dir(target):
        if admitted is not None and target.is_relative_to(tree.root):
            prefix = target.relative_to(tree.root).as_posix().rstrip("/")
            below = prefix + "/" if prefix else ""
            return [name for name in admitted if name.startswith(below)]
        return [
            _rel_or_abs(path, tree.root) for path in tree.rglob(target, "*") if tree.is_file(path)
        ]
    return []


def resolve_targets(tree: SourceTree, argv: list[str]) -> tuple[list[str], list[str]]:
    """Return sorted explicit files and any original arguments that do not exist."""
    targets = [_resolved_target(tree, argument) for argument in argv]
    missing = [arg for arg, target in zip(argv, targets, strict=True) if not _exists(tree, target)]
    if missing:
        return [], missing
    admitted = _source_files(tree)
    files = [file for target in targets for file in _files_in_target(tree, target, admitted)]
    return sorted(set(files)), []


def python_files(tree: SourceTree, roots: Iterable[Path]) -> list[Path]:
    """List Python source files below `roots`, using git admission when available."""
    admitted = _source_files(tree)
    files = {
        file
        for target in roots
        for file in _files_in_target(tree, target, admitted)
        if file.endswith(".py")
    }
    return [tree.root / file for file in sorted(files)]


# ---------------------------------------------------------------------------
# Remaining `meizel.api` surface (Phase 3b migration boundary)
# ---------------------------------------------------------------------------


def parse_policy(text: str) -> tuple[PolicyLike, list[str]]:
    """Parse and validate `meizel.policy.toml` text via `meizel.api.allowances`."""
    return allowances.parse(text)


def load_policy_allowances(repo_root: Path) -> PolicyLike:
    """Load `repo_root/meizel.policy.toml`, returning an empty policy if absent."""
    path = repo_root / POLICY
    if not path.is_file():
        return allowances.Policy()
    policy, problems = allowances.parse(path.read_bytes().decode("utf-8"))
    if problems:
        raise ValueError(f"{POLICY}: {problems[0]}")
    return policy


def budget_files(
    targets: list[Path], repo_root: Path, structure_dirs: tuple[str, ...]
) -> set[Path]:
    """Python files governed by the line budget under `targets`."""
    try:
        return limits.budget_files(targets, repo_root, structure_dirs)
    except MeizelError as exc:
        raise StructureToolError(str(exc)) from exc


def check_budgets(
    targets: list[Path],
    directory_targets: list[Path],
    repo_root: Path,
    structure_dirs: tuple[str, ...],
    *,
    changed: Collection[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Evaluate file-line and directory-entry budgets via `meizel.api.limits`."""
    try:
        return limits.check(targets, directory_targets, repo_root, structure_dirs, changed=changed)
    except MeizelError as exc:
        raise StructureToolError(str(exc)) from exc


def tracked_children(listing: str) -> dict[str, set[str]]:
    """Map tracked directory paths to their direct entries (excluding `meizel.toml`)."""
    return _meizel_tracked_children(listing)


@dataclass(frozen=True)
class TypeScanContext:
    """Adapter around `meizel`'s Python scanner for `TYPE_CHECKING` and import facts."""

    _universe: Universe
    _sources: Sources
    _policy: allowances.Policy
    _allowed: frozenset[str]
    _packages: tuple[str, ...]
    files: set[Path]

    @property
    def policy(self) -> PolicyLike:
        return self._policy

    @property
    def universe_files(self) -> Collection[str]:
        return self._universe.files

    @property
    def universe_dirs(self) -> frozenset[str]:
        return self._universe.dirs

    def load_text(self, rel: str) -> str:
        return self._universe.repo.load_text(rel)

    def in_scope(self, path: Path, rel: str) -> bool:
        return path in self.files and type_checking_in_scope(rel, self._packages)

    def scan(self, rel: str, tree: ast.Module) -> tuple[list[str], list[ImportFact]]:
        walrus = any(isinstance(node, ast.NamedExpr) for node in ast.walk(tree))
        scanned = scan_tree(
            self._universe, rel, tree, self._sources, walrus=walrus, policy=self._policy
        )
        tc_errors = [
            f"{rel}:{line}: {message}"
            for line, message in type_checking_violations(
                type_checking_lines(scanned), rel, self._allowed, self._packages
            )
        ]
        facts = [ImportFact(f.src, f.dst, f.line, f.names) for f in scanned.facts]
        return tc_errors, facts


def load_type_scan_context(
    argv: list[str],
    repo_root: Path,
    *,
    iter_py_files: Callable[[list[Path], Path], list[Path]],
) -> tuple[TypeScanContext | None, list[str]]:
    """Load `meizel` universe, policy and manifests needed to scan one checkout."""
    universe = load_universe(repo_root)
    policy, policy_problems = load_policy(universe)
    manifests, manifest_problems = load_manifests(universe, policy.state_kinds)
    if manifest_problems or policy_problems:
        return None, [
            f"{diag.path}:{diag.line}: {diag.message}"
            for diag in [*manifest_problems, *policy_problems]
        ]
    root_manifest = manifests.get("")
    type_packages = select_packages(
        root_manifest.roles if root_manifest else {},
        "application",
        "standalone",
        "tooling",
        "templates",
        "tests",
    )
    roots = (
        [Path(arg).resolve() for arg in argv]
        if argv
        else [repo_root / directory for directory in type_packages] + [repo_root / "conftest.py"]
    )
    return (
        TypeScanContext(
            _universe=universe,
            _sources=Sources(),
            _policy=policy,
            _allowed=frozenset(policy.reasons("type-checking", "files")),
            _packages=type_packages,
            files=set(iter_py_files(roots, repo_root)),
        ),
        [],
    )
