"""Single adapter boundary between `scripts/` (plus `tests/ci/`) and the `meizel` CLI.

Stdlib/git/TOML helpers live here locally, and policy parsing, structure budgets,
and Python import/`TYPE_CHECKING` facts are delegated to `python -m meizel ... --json`
so zero Python source files under this repository import `meizel` internals — see
`scripts/docs/meizel-adapter.md`.
"""

from __future__ import annotations

import ast
import errno
import functools
import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TypeGuard

from scripts.rules.contracts import POLICY, ImportFact, PolicyLike, is_test_path, object_of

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
# `meizel` CLI JSON adapter (zero `meizel` Python imports)
# ---------------------------------------------------------------------------

_TYPE_CHECKING_MESSAGE = (
    "`if TYPE_CHECKING:` is banned — import the real type at its light owner. Runtime type-hint "
    "introspection cannot resolve a type-only import; keep heavy construction in its factory "
    "rather than hiding its type. Why: this is an application, not a library: every dependency "
    "loads on the runtime path anyway, so the guard saves no work here and costs the annotations "
    "— the checker reads a type the running process never imported, and whoever guards here owns "
    "a type nothing outside the checker can produce. See docs/conventions/python-conventions.md "
    "(no `if TYPE_CHECKING:`)."
)
_BUILTIN_RULE_SECTIONS: Mapping[str, Mapping[str, str]] = {"type-checking": {"files": "reasons"}}


@dataclass(frozen=True, slots=True)
class BudgetReport:
    """Structured result returned by `meizel budgets check --json`."""

    files: set[Path]
    violations: list[str]
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class _Policy:
    sections: Mapping[str, Mapping[str, str]] = field(default_factory=dict[str, Mapping[str, str]])
    listed: Mapping[tuple[str, str], Mapping[str, str]] = field(
        default_factory=dict[tuple[str, str], Mapping[str, str]]
    )
    named: Mapping[tuple[str, str], tuple[str, ...]] = field(
        default_factory=dict[tuple[str, str], tuple[str, ...]]
    )

    def section_shape(self, rule: str, section: str) -> str | None:
        rule_sections = _BUILTIN_RULE_SECTIONS.get(rule) or self.sections.get(rule, {})
        return rule_sections.get(section, rule_sections.get("*"))

    def _known(self, rule: str, section: str, *shapes: str) -> None:
        if (rule in _BUILTIN_RULE_SECTIONS or rule in self.sections) and (
            self.section_shape(rule, section) not in shapes
        ):
            raise KeyError(f"{POLICY} has no {' or '.join(shapes)} section [{rule}] {section}")

    def reasons(self, rule: str, section: str) -> dict[str, str]:
        self._known(rule, section, "reasons", "readers")
        return dict(self.listed.get((rule, section), {}))

    def names(self, rule: str, section: str) -> tuple[str, ...]:
        self._known(rule, section, "names")
        return self.named.get((rule, section), ())


def _run_meizel(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — invokes installed meizel CLI via own interpreter
        [sys.executable, "-m", "meizel", "--repo", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _decode_json_object(raw: str, label: str) -> Mapping[str, object]:
    try:
        payload = object_of(json.loads, raw)
    except json.JSONDecodeError as exc:
        raise StructureToolError(f"{label} returned invalid JSON: {exc}") from exc
    if not is_mapping(payload):
        raise StructureToolError(f"{label} returned a non-object JSON payload")
    return payload


def _cli_error(result: subprocess.CompletedProcess[str], label: str) -> str:
    return result.stderr.strip() or result.stdout.strip() or f"{label} exited {result.returncode}"


def _str_list_field(payload: Mapping[str, object], key: str, label: str) -> list[str]:
    value = payload.get(key)
    if not _is_str_list(value):
        raise StructureToolError(f"{label} payload field {key!r} must be a list of strings")
    return value


def _str_map(value: object, label: str) -> dict[str, str]:
    if not is_mapping(value) or not all(isinstance(v, str) for v in value.values()):
        raise StructureToolError(f"{label} must be a mapping of string values")
    return {k: str(v) for k, v in value.items()}


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _nested_str_tables(raw: object, label: str) -> Mapping[str, Mapping[str, object]]:
    if not is_mapping(raw):
        raise StructureToolError(f"{label} must be a mapping of rule tables")
    out: dict[str, Mapping[str, object]] = {}
    for rule, table in raw.items():
        if not is_mapping(table):
            raise StructureToolError(f"{label} invalid table for {rule!r}")
        out[rule] = table
    return out


def _policy_from_payload(payload: Mapping[str, object]) -> _Policy:
    if not payload.get("present"):
        return _Policy()
    label = "meizel policy show"
    raw_sections = payload.get("sections")
    if not is_mapping(raw_sections):
        raise StructureToolError(f"{label} payload must contain sections")
    sections = {r: _str_map(t, f"{label} sections.{r}") for r, t in raw_sections.items()}
    listed = {
        (r, s): _str_map(e, f"{label} [{r}.{s}]")
        for r, t in _nested_str_tables(payload.get("listed"), f"{label} listed").items()
        for s, e in t.items()
    }
    named: dict[tuple[str, str], tuple[str, ...]] = {}
    for r, t in _nested_str_tables(payload.get("named"), f"{label} named").items():
        for s, items in t.items():
            if not _is_str_list(items):
                raise StructureToolError(f"{label} invalid named list for [{r}] {s}")
            named[(r, s)] = tuple(items)
    return _Policy(sections=sections, listed=listed, named=named)


def parse_policy(text: str) -> tuple[PolicyLike, list[str]]:
    """Parse and validate `meizel.policy.toml` text via `meizel policy show --json`."""
    with tempfile.TemporaryDirectory() as tmp:
        _ = (Path(tmp) / POLICY).write_text(text, encoding="utf-8")
        result = _run_meizel(Path(tmp), "policy", "show", "--json")
    if result.returncode == 0:
        return _policy_from_payload(_decode_json_object(result.stdout, "meizel policy show")), []
    if result.returncode == 2:
        return _Policy(), [_cli_error(result, "meizel policy show").removeprefix(f"{POLICY}: ")]
    raise StructureToolError(_cli_error(result, "meizel policy show"))


def load_policy_allowances(repo_root: Path) -> PolicyLike:
    """Load `repo_root/meizel.policy.toml` via `meizel policy show --json`."""
    result = _run_meizel(repo_root, "policy", "show", "--json")
    if result.returncode == 0:
        return _policy_from_payload(_decode_json_object(result.stdout, "meizel policy show"))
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
        result = _run_meizel(repo_root, *args)
    if result.returncode not in (0, 1):
        raise StructureToolError(_cli_error(result, "meizel budgets check"))
    payload = _decode_json_object(result.stdout, "meizel budgets check")
    raw_files = payload.get("files")
    if not is_object_list(raw_files):
        raise StructureToolError("meizel budgets check payload field 'files' must be a list")
    files = {
        repo_root / str(e["path"])
        for e in raw_files
        if is_mapping(e) and isinstance(e.get("path"), str)
    }
    if len(files) != len(raw_files):
        raise StructureToolError("meizel budgets check payload 'files' entry is invalid")
    return BudgetReport(
        files=files,
        violations=_str_list_field(payload, "violations", "meizel budgets check"),
        warnings=_str_list_field(payload, "warnings", "meizel budgets check"),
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


def tracked_children(listing: str) -> dict[str, set[str]]:
    """Map tracked directory paths to their direct entries (excluding `meizel.toml`)."""
    if listing and not listing.endswith("\0"):
        raise ValueError("tracked Git paths are not NUL-terminated")
    children: dict[str, set[str]] = {}
    for name in listing.split("\0")[:-1]:
        path = PurePosixPath(name)
        if not path.parts or path.is_absolute() or ".." in path.parts or path.as_posix() != name:
            raise ValueError(f"invalid tracked Git path: {name!r}")
        if path.name == _MANIFEST:
            continue
        for depth, child in enumerate(path.parts):
            children.setdefault("/".join(path.parts[:depth]), set()).add(child)
    return children


def _type_checking_in_scope(rel_path: str, packages: tuple[str, ...]) -> bool:
    return rel_path == "conftest.py" or (
        rel_path.endswith(".py")
        and not rel_path.rsplit("/", 1)[-1].startswith("test_")
        and rel_path.split("/", 1)[0] in packages
    )


def _ancestor_dirs(paths: Iterable[str]) -> frozenset[str]:
    dirs: set[str] = {""}
    for path in paths:
        parent = path.rpartition("/")[0]
        while parent and parent not in dirs:
            dirs.add(parent)
            parent = parent.rpartition("/")[0]
    return frozenset(dirs)


def _dotted_name(node: ast.expr, aliases: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value, aliases)
        return f"{prefix}.{node.attr}" if prefix is not None else None
    return None


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                local = a.asname or a.name.split(".", 1)[0]
                aliases[local] = a.name if a.asname else local
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for a in node.names:
                if a.name != "*":
                    aliases[a.asname or a.name] = f"{node.module}.{a.name}"
    return aliases


def _untracked_tc_errors(
    rel: str, tree: ast.Module, allowed: frozenset[str], packages: tuple[str, ...]
) -> list[str]:
    if rel in allowed or not _type_checking_in_scope(rel, packages):
        return []
    aliases = _import_aliases(tree)
    lines = sorted(
        {
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and _dotted_name(node.test, aliases) == "typing.TYPE_CHECKING"
        }
    )
    return [f"{rel}:{line}: {_TYPE_CHECKING_MESSAGE}" for line in lines]


def _resolve_module(dotted: str, admitted: Collection[str]) -> str | None:
    base = dotted.replace(".", "/")
    return next((p for p in (f"{base}.py", f"{base}/__init__.py") if p in admitted), None)


def _import_from_facts(
    rel: str, node: ast.ImportFrom, pkg_parts: list[str], admitted: Collection[str]
) -> list[ImportFact]:
    if node.level > 0:
        up = node.level - 1
        if up > len(pkg_parts):
            return []
        prefix = ".".join(pkg_parts[: len(pkg_parts) - up])
        module = f"{prefix}.{node.module}" if prefix and node.module else (node.module or prefix)
    else:
        module = node.module or ""
    if not module:
        return []
    facts: list[ImportFact] = []
    pkg_names: list[str] = []
    for alias in node.names:
        if (sub := _resolve_module(f"{module}.{alias.name}", admitted)) is not None:
            facts.append(ImportFact(rel, sub, node.lineno, ()))
        elif alias.name != "*":
            pkg_names.append(alias.name)
    if pkg_names and (dst := _resolve_module(module, admitted)) is not None:
        facts.append(ImportFact(rel, dst, node.lineno, tuple(pkg_names)))
    return facts


def _untracked_import_facts(
    rel: str, tree: ast.Module, admitted: Collection[str]
) -> list[ImportFact]:
    """Resolve direct imports for working-tree files not yet present in `git ls-files`."""
    facts: list[ImportFact] = []
    pkg_parts = rel.split("/")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            facts.extend(
                ImportFact(rel, dst, node.lineno, ())
                for alias in node.names
                if (dst := _resolve_module(alias.name, admitted)) is not None
            )
        elif isinstance(node, ast.ImportFrom):
            facts.extend(_import_from_facts(rel, node, pkg_parts, admitted))
    return facts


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
        return path in self.files and _type_checking_in_scope(rel, self._packages)

    def scan(self, rel: str, tree: ast.Module) -> tuple[list[str], list[ImportFact]]:
        if rel in self._scanned_files:
            return list(self._tc_errors_by_path.get(rel, ())), list(self._facts_by_src.get(rel, ()))
        # Untracked working-tree `.py` fallback: `meizel facts` indexes git-tracked paths only.
        return (
            _untracked_tc_errors(rel, tree, self._allowed, self._packages),
            _untracked_import_facts(rel, tree, self._admitted_files),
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


def _fact_from_row(row: object, label: str) -> ImportFact:
    if not is_mapping(row):
        raise StructureToolError(f"{label} payload 'facts' entry must be an object")
    src, dst, line, names = row.get("src"), row.get("dst"), row.get("line"), row.get("names", [])
    if not (
        isinstance(src, str) and isinstance(dst, str) and _is_int(line) and _is_str_list(names)
    ):
        raise StructureToolError(f"{label} payload 'facts' entry is invalid")
    return ImportFact(src, dst, line, tuple(names))


def _tc_from_row(row: object, label: str) -> tuple[str, str] | None:
    if not is_mapping(row):
        raise StructureToolError(f"{label} payload 'type_checking' entry must be an object")
    path, line, msg, ok = row.get("path"), row.get("line"), row.get("message"), row.get("allowed")
    if not (
        isinstance(path, str) and _is_int(line) and isinstance(msg, str) and isinstance(ok, bool)
    ):
        raise StructureToolError(f"{label} payload 'type_checking' entry is invalid")
    return None if ok else (path, f"{path}:{line}: {msg}")


def _parse_facts(
    payload: Mapping[str, object],
) -> tuple[
    frozenset[str],
    tuple[str, ...],
    frozenset[str],
    dict[str, tuple[ImportFact, ...]],
    dict[str, tuple[str, ...]],
]:
    label = "meizel facts"
    scanned = frozenset(_str_list_field(payload, "files", label))
    packages = tuple(_str_list_field(payload, "type_checking_packages", label))
    allowed = frozenset(_str_list_field(payload, "type_checking_allowed", label))
    raw_facts, raw_tc = payload.get("facts"), payload.get("type_checking")
    if not (is_object_list(raw_facts) and is_object_list(raw_tc)):
        raise StructureToolError(f"{label} payload must contain 'facts' and 'type_checking' lists")
    facts_grouped: dict[str, list[ImportFact]] = {}
    for row in raw_facts:
        fact = _fact_from_row(row, label)
        facts_grouped.setdefault(fact.src, []).append(fact)
    tc_grouped: dict[str, list[str]] = {}
    for row in raw_tc:
        if (item := _tc_from_row(row, label)) is not None:
            tc_grouped.setdefault(item[0], []).append(item[1])
    return (
        scanned,
        packages,
        allowed,
        {k: tuple(v) for k, v in facts_grouped.items()},
        {k: tuple(v) for k, v in tc_grouped.items()},
    )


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
    result = _run_meizel(repo_root, "facts", "--lang", "python", "--json", *targets)
    if result.returncode == 2:
        return None, [line for line in _cli_error(result, "meizel facts").splitlines() if line]
    if result.returncode != 0:
        raise StructureToolError(_cli_error(result, "meizel facts"))
    scanned, type_packages, allowed, facts_by_src, tc_by_path = _parse_facts(
        _decode_json_object(result.stdout, "meizel facts")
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
