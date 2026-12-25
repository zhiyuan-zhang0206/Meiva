"""Read-only checkout view, git `ls-files` admission cache, and target scoping helpers."""

from __future__ import annotations

import errno
import functools
import os
import stat
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from scripts.rules.checkout_values import Roles, StructureToolError, parse_roles
from scripts.rules.contracts import POLICY, is_test_path
from scripts.rules.path_values import MANIFEST, decode_source, is_str_list, is_str_table

_ONLY_FLAG = "--only"
_ABSENT = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
_LINT_TOOLING = ("uv.lock", POLICY)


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


def roles_at(root: Path) -> Roles:
    """Read and parse `[roles]` from `root/meizel.toml`."""
    path = root / MANIFEST
    try:
        text = path.read_bytes().decode("utf-8")
    except OSError as error:
        raise StructureToolError(f"{path}: cannot read the roles: {error}") from error
    return parse_roles(text, label=str(path))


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
    tooling = lint_table.get("tooling") if is_str_table(lint_table) else None
    if not is_str_list(tooling) or not all(tooling):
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
