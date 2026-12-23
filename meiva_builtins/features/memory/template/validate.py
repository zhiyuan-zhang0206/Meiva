#!/usr/bin/env python3
# meiva:note
# Validate shared notes in the Vault memory tree. The standalone seed owns the
# single-note rules; its CLI scans memory/.

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import ParamSpec, TypedDict, TypeGuard

import yaml

_RESERVED = {"MEMORY.md", "index.md", "AGENTS.md"}
_BUNDLE = Path(__file__).resolve().parent


# meiva:note
# The pool's Markdown files: those in the git index of the checkout, as the index generator reads
# them (`pool_ops.collect`). A draft that another agent has not staged yet therefore cannot refuse
# everyone's commit, and a staged one is checked before it is committed. Outside a checkout, the
# files on disk. A hook may run with GIT_DIR set, so git is asked at the checkout's root.
def pool_files(memory: Path) -> list[Path]:
    root = next((path for path in (memory, memory.parent) if (path / ".git").exists()), None)
    if root is None:
        return sorted(path for path in memory.rglob("*.md") if path.is_file())
    listed = subprocess.run(  # noqa: S603 — fixed git argv
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.md"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    tracked = (root / name for name in listed.stdout.split("\0") if name)
    return sorted(path for path in tracked if path.is_relative_to(memory) and path.is_file())


_FM_KEY_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*): (.*)$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_OFFSET_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})$")
_ALLOWED_OKF_KEYS = frozenset({"description", "verified", "stale_after"})
_MISREAD_STRING_KEYS = ("description", "verified", "stale_after")


def _is_str_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


_P = ParamSpec("_P")


# meiva:note
# `function(*args, **kwargs)` read as an `object`: `yaml.safe_load` is typed `Any`, and this script
# also runs standalone inside a pool checkout, so it carries its own copy of the repository's
# `base.host.boundary.untyped.object_of` instead of importing `base`. It spells the parameters with
# `ParamSpec` rather than the Python 3.12 type-parameter syntax because the pool's `python3` need not
# be 3.12 (UP047 is waived for that reason).
def _object_of(  # noqa: UP047
    function: Callable[_P, object], /, *args: _P.args, **kwargs: _P.kwargs
) -> object:
    return function(*args, **kwargs)


def _misread_frontmatter_keys(fm_raw: str) -> list[str]:
    """Return keys whose raw line text differs from the YAML-parsed string value.

    An unquoted ' #' or ': ' inside a value silently truncates it (comment /
    nested mapping), so the parsed value drops the tail (143 pool
    files affected). Writer-side quoting is the real fix; this is the backstop.
    """
    bad: list[str] = []
    for line in fm_raw.splitlines():
        m = _FM_KEY_LINE_RE.match(line)
        if not m:
            continue
        key, raw = m.group(1), m.group(2)
        if key not in _MISREAD_STRING_KEYS or not raw or raw.startswith(('"', "'", "|", ">")):
            continue
        try:
            parsed = _object_of(yaml.safe_load, line)
        except yaml.YAMLError:
            continue
        value = parsed.get(key) if _is_str_dict(parsed) else None
        if isinstance(value, str) and value != raw:
            bad.append(key)
    return bad


def _frontmatter_problem(content: str) -> tuple[dict[str, object] | None, str | None, str | None]:
    """`(frontmatter, raw frontmatter text, error)` of a note's text; one side is None."""
    if not content.startswith("---\n"):
        return {}, "", None
    parts = content.split("---\n", 2)
    if len(parts) < 3:
        return None, None, "Unclosed YAML frontmatter"
    try:
        fm = _object_of(yaml.safe_load, parts[1])
    except yaml.YAMLError as e:
        return None, None, f"Invalid YAML: {e}"
    if not _is_str_dict(fm):
        return None, None, "Frontmatter must be a YAML mapping"
    return fm, parts[1], None


def _optional_okf_field_errors(fm: dict[str, object]) -> list[str]:
    errors: list[str] = []
    for key in fm:
        if key not in _ALLOWED_OKF_KEYS:
            errors.append(
                f"Frontmatter key {key!r} is forbidden; allowed keys: description, verified, stale_after"
            )
    for date_key in ("verified", "stale_after"):
        if date_key in fm and fm[date_key] is not None:
            val = fm[date_key]
            if not (
                isinstance(val, str)
                and (_DATE_ONLY_RE.fullmatch(val) or _OFFSET_DATETIME_RE.fullmatch(val))
            ):
                errors.append(
                    f"Field '{date_key}' must be a quoted YYYY-MM-DD date string: {val!r}"
                )
    return errors


def source_repos(vault: Path, repos: Mapping[str, Path] | None = None) -> dict[str, Path]:
    # meiva:note
    # `/repos/<alias>/` links: an explicit mapping first, then the pool's own `repos/<alias>`
    # (a checkout or a symlink to one), then this platform's checkout at its usual places.
    mapped = (
        {alias.name: alias.resolve() for alias in (vault / "repos").iterdir()}
        if (vault / "repos").is_dir()
        else {}
    )
    for candidate in (vault.parent / "source", vault.parent.parent / "Meiva"):
        if candidate.is_dir():
            mapped.setdefault("meiva", candidate.resolve())
    mapped.update(repos or {})
    return mapped


def _link_target(text: str, start: int) -> str | None:
    depth = 1
    escaped = False
    for end in range(start, len(text)):
        char = text[end]
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                raw = text[start:end].strip()
                if raw.startswith("<") and ">" in raw:
                    return raw[1 : raw.index(">")]
                return raw.split()[0] if raw else ""
    return None


def _prose_lines(content: str) -> tuple[int, list[str]]:
    """The body's lines with fenced code blanked out, and how many lines come before the body."""
    parts = note_parts(content)
    body = parts[1] if parts is not None else content
    lines: list[str] = []
    fence = ""
    for line in body.splitlines(keepends=True):
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if match:
            marker = match.group(1)
            if not fence:
                fence = marker
            elif (
                marker[0] == fence[0]
                and len(marker) >= len(fence)
                and not line[match.end() :].strip()
            ):
                fence = ""
            lines.append("\n" if line.endswith("\n") else "")
        else:
            lines.append("\n" if fence and line.endswith("\n") else "" if fence else line)
    return content.count("\n") - body.count("\n"), lines


# A link's text may hold brackets of its own, one level deep: `[the [old] rule](old.md)`.
_LINK_RE = re.compile(r"(?<!!)\[(?:[^\[\]\\]|\\.|\[[^\[\]]*\])*\]\(")


def body_links(content: str) -> list[tuple[int, str]]:
    # meiva:note
    # Extract inline Markdown links outside fenced and inline code, retaining line numbers.
    offset, lines = _prose_lines(content)
    text = "".join(lines)
    text = re.sub(
        r"(?<!`)(`+)(?!`)(.*?)\1(?!`)", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S
    )
    links: list[tuple[int, str]] = []
    for match in _LINK_RE.finditer(text):
        target = _link_target(text, match.end())
        if target is not None:
            links.append((offset + text.count("\n", 0, match.start()) + 1, target))
    return links


def resolve_link(
    note: Path, vault: Path, target: str, repos: Mapping[str, Path] | None = None
) -> tuple[Path, Path]:
    # meiva:note
    # Return (file, Git repository root); reject protocols, escapes, and non-files.
    raw = target.split("#", 1)[0]
    if not raw or ":" in raw or raw.startswith("//"):
        raise ValueError("malformed_source")
    vault = vault.resolve()
    repo = vault
    if raw.startswith("/repos/"):
        parts = raw.lstrip("/").split("/", 2)
        if len(parts) != 3 or not parts[1] or not parts[2]:
            raise ValueError("malformed_source")
        alias, rel = parts[1:]
        repo = source_repos(vault, repos).get(alias, vault / "repos" / alias).resolve()
        resolved = (repo / rel).resolve()
    else:
        resolved = (
            (vault / raw.lstrip("/")) if raw.startswith("/") else note.parent / raw
        ).resolve()
    if not resolved.is_relative_to(repo):
        raise ValueError("malformed_source")
    if not resolved.exists():
        raise ValueError("missing_path")
    if not resolved.is_file():
        raise ValueError("not_a_file")
    return resolved, repo


def _is_repo_link(target: str) -> bool:
    return target.startswith("/repos/")


def _note_vault(note: Path) -> Path:
    return next((parent.parent for parent in note.parents if parent.name == "memory"), note.parent)


def validate_file(
    file_path: Path,
    *,
    vault: Path | None = None,
    repos: Mapping[str, Path] | None = None,
    skip_repo_links: bool = False,
) -> list[str]:
    """Validate a single OKF concept file. Returns list of error messages.

    `skip_repo_links` leaves out links into code checkouts, which this machine may not have."""
    errors: list[str] = []

    if not file_path.is_file():
        return [f"File not found: {file_path}"]

    try:
        content = file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return ["File is not valid UTF-8"]

    fm, fm_raw, problem = _frontmatter_problem(content)
    if problem is not None:
        return [problem]
    assert fm is not None and fm_raw is not None  # noqa: S101

    if re.search(r"<!--\s*(?:agent|ava)-[^>]*-->", content):
        errors.append("Legacy HTML attribution comments are forbidden")

    errors.extend(_optional_okf_field_errors(fm))
    for line, target in body_links(content):
        if skip_repo_links and _is_repo_link(target):
            continue
        try:
            resolve_link(file_path, vault or _note_vault(file_path), target, repos)
        except ValueError as exc:
            errors.append(f"Line {line}: {exc}: {target}")

    for key in _misread_frontmatter_keys(fm_raw):
        errors.append(
            f"Field '{key}' is YAML-misread: raw text differs from the parsed value "
            f"(an unquoted ' #' or ': ' truncates it) — wrap the value in double quotes"
        )

    return errors


# --- One note on its own ---
# The rules above that look at a single note, as one call: what a writer can check on the note it
# just wrote without the rest of the pool. Directory shape, indexes and pointers need the pool and
# are not part of it.


def note_char_cap() -> int:
    """The commit hook's per-note character cap: same variable, same default."""
    return int(os.environ.get("MEIVA_MEMORY_NOTE_CAP") or "8000")


def is_note_name(fname: str) -> bool:
    """Whether a file name is a note: a .md file that is not an index or another reserved file."""
    return fname.endswith(".md") and fname not in _RESERVED


def note_parts(content: str) -> tuple[dict[str, object], str] | None:
    """`(frontmatter, body)` of a note's text; None when its frontmatter is missing or invalid."""
    if not content.startswith("---\n"):
        return {}, content
    fm, _fm_raw, problem = _frontmatter_problem(content)
    if problem is not None or fm is None:
        return None
    return fm, content.split("---\n", 2)[2]


# meiva:note
# Single-note checks combine OKF validation with the character cap; reserved files skip the cap.
def validate_note(
    file_path: Path, *, vault: Path | None = None, skip_repo_links: bool = False
) -> list[str]:
    errors = validate_file(file_path, vault=vault, skip_repo_links=skip_repo_links)
    if file_path.name in _RESERVED:
        return errors
    try:
        content = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):  # already reported by validate_file
        return errors
    cap = note_char_cap()
    if len(content) > cap:
        errors.append(f"Note is {len(content)} characters, over the {cap} cap")
    return errors


# --- Directory structure limits (hard rules, no skip) ---
# Every directory: at most MAX_FILES_PER_DIR markdown notes and at most
# MAX_SUBDIRS_PER_DIR subdirectories. Depth is deliberately UNLIMITED — deep
# structures (e.g. school -> term -> course -> notes) are legitimate. When a
# directory exceeds a limit, restructure it (split into topical subdirs) rather
# than skirting the rule; the memory steward consolidates such refactors.

MAX_FILES_PER_DIR = 20
MAX_SUBDIRS_PER_DIR = 20


def validate_structure(bundle: Path) -> list[str]:
    """Directory-shape limits. Returns list of error strings.

    Only a directory with a note below it counts: git stores no other, so counting those on disk
    would report a cap that the committed pool does not exceed."""
    errors: list[str] = []
    files: Counter[Path] = Counter()
    subdirs: dict[Path, set[Path]] = {}
    for path in pool_files(bundle):
        rel = path.relative_to(bundle).parent
        if any(part.startswith(".") for part in rel.parts):
            continue
        files[rel] += path.name != "index.md"
        if path.name in _RESERVED:
            continue
        while rel != rel.parent:
            subdirs.setdefault(rel.parent, set()).add(rel)
            rel = rel.parent
    for rel in sorted({*files, *subdirs}):
        n_files = files[rel]
        n_dirs = len(subdirs.get(rel, ()))
        label = str(rel) if str(rel) != "." else "(root)"
        if n_files > MAX_FILES_PER_DIR:
            errors.append(
                f"{label}: {n_files} md files, over the {MAX_FILES_PER_DIR} cap — "
                "split into topical subdirectories"
            )
        if n_dirs > MAX_SUBDIRS_PER_DIR:
            errors.append(
                f"{label}: {n_dirs} subdirectories, over the {MAX_SUBDIRS_PER_DIR} cap — "
                "merge or re-group"
            )
    return errors


# --- Fact-check declarations (Setup section truthiness checks) ---
# Any note (the MEMORY.md Setup section in particular) can declare a self-verifying fact
# as an HTML comment; validate.py executes it and fails the check when the fact
# no longer holds. This is the backstop for stale claims like "develop branch
# integration" surviving for weeks after the branch was deleted.
#
#   <!-- fact-check: test -d ~/Meiva -->                       # command exit 0 = fact holds
#   <!-- fact-check: ! git -C ~/Meiva rev-parse --verify develop -->   # ! negates: command exit 0 = fact FAILS
#
# Only a whitelist of read-only commands is allowed (git / test / ls), so a
# fact-check can never mutate anything. "~" is expanded. At most
# _FACTCHECK_MAX per file keeps runtime bounded.

_FACTCHECK_ALLOWED = {"git", "test", "ls"}
_FACTCHECK_MAX = 20
_FACTCHECK_RE = re.compile(r"<!--\s*fact-check:\s*(!)?\s*([^\n]+?)\s*-->")


def validate_factchecks(bundle: Path) -> list[str]:
    """Execute declared fact-checks; return list of error strings."""
    errors: list[str] = []
    for fp in pool_files(bundle):
        try:
            content = fp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        count = 0
        for m in _FACTCHECK_RE.finditer(content):
            count += 1
            if count > _FACTCHECK_MAX:
                errors.append(f"{fp.name}: over {_FACTCHECK_MAX} fact-checks — trim")
                break
            negate = bool(m.group(1))
            cmdline = m.group(2).strip()
            parts = cmdline.split()
            if not parts or parts[0] not in _FACTCHECK_ALLOWED:
                errors.append(
                    f"{fp.name}: fact-check command not whitelisted: {cmdline[:60]!r} "
                    f"(allowed: {sorted(_FACTCHECK_ALLOWED)})"
                )
                continue
            argv = [str(Path(a).expanduser()) for a in parts]
            try:
                # S603: whitelist above (git/test/ls only) keeps this read-only
                rc = subprocess.run(  # noqa: S603
                    argv, capture_output=True, timeout=15, check=False
                ).returncode
                ok = (rc == 0) != negate
            except (
                OSError,
                subprocess.TimeoutExpired,
            ):  # unrunnable or hung: reported as FAILED below
                ok = False
            if not ok:
                errors.append(f"{fp.name}: fact-check FAILED: {'!' if negate else ''}{cmdline}")
    return errors


# --- Pointer integrity (MEMORY.md index vs actual notes) ---
# The index must point at every note exactly once, and every pointer target
# must exist. Catches hand-edited pointers to renamed/missing files and
# duplicate lines (both observed in production).


def _pointer_target_errors(seen: dict[str, int]) -> list[str]:
    errors: list[str] = []
    for t, n in seen.items():
        if n > 1:
            errors.append(f"MEMORY.md: duplicate pointer {t} ({n}x)")
    return errors


def _pointer_notes(bundle: Path) -> list[Path]:
    return [fp for fp in pool_files(bundle) if fp.name not in _RESERVED]


def _pointer_coverage_errors(bundle: Path, seen: dict[str, int]) -> list[str]:
    """Root-level notes need a file pointer; directories holding notes need a directory pointer."""
    errors: list[str] = []
    # Root-level notes: file-level coverage. Everything under a directory is
    # covered by that directory's pointer (progressive disclosure via index.md).
    notes = _pointer_notes(bundle)
    for fp in notes:
        if fp.parent != bundle:
            continue
        rel = fp.name
        if rel not in seen:
            errors.append(f"orphan note (no pointer in MEMORY.md): {rel}")

    # Directories holding notes need a pointer line to them (or their index.md).
    dirs_with_notes: set[str] = set()
    for fp in notes:
        if fp.parent == bundle:
            continue
        rel_dir = fp.relative_to(bundle).parent.as_posix()
        dirs_with_notes.add(rel_dir)
        while "/" in rel_dir:
            rel_dir = rel_dir.rsplit("/", 1)[0]
            dirs_with_notes.add(rel_dir)
    for d in sorted(dirs_with_notes):
        if "/" in d:
            continue  # subdirectories are enumerated by their parent's index.md
        pointed = any(
            t == d + "/" or t == d + "/index.md" or t.startswith(d + "/index.md") for t in seen
        )
        if not pointed:
            errors.append(f"directory without pointer: {d}/")
    return errors


def validate_pointers(bundle: Path) -> list[str]:
    """MEMORY.md pointer targets exist, unique, and cover every note."""
    mem = bundle / "MEMORY.md"
    if not mem.is_file():
        return []
    try:
        content = mem.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ["MEMORY.md unreadable"]

    errors: list[str] = []
    seen: dict[str, int] = {}
    bundle = bundle.resolve()
    for _, target in body_links(content):
        if not target.split("#", 1)[0].endswith(".md") or _is_repo_link(target):
            continue  # a file in a code checkout is no note; validate_file checks that link
        try:
            resolved, _repo = resolve_link(mem, bundle.parent, target)
        except ValueError:
            errors.append(f"MEMORY.md: pointer target invalid: {target}")
            continue
        if not resolved.is_relative_to(bundle):
            continue
        normalized = resolved.relative_to(bundle).as_posix()
        seen[normalized] = seen.get(normalized, 0) + 1

    return [
        *errors,
        *_pointer_target_errors(seen),
        *_pointer_coverage_errors(bundle, seen),
    ]


# --- Repeated index lines ---
# `.gitattributes` merges the index files with `merge=union`, which keeps the lines of both sides:
# a line that both sides changed comes out twice, and nothing stops at a conflict to show it.

_INDEX_BULLET_RE = re.compile(r"\s*[-*]\s+\[")


def _repeated_line_errors(index: Path, label: str) -> list[str]:
    try:
        content = index.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):  # reported by validate_file
        return []
    errors: list[str] = []
    offset, prose = _prose_lines(content)
    lines = {number: line.strip() for number, line in enumerate(prose, offset + 1)}
    first: dict[str, int] = {}
    for number, line in lines.items():
        if not line or line == "---" or line.startswith("#"):
            continue
        if line in first:
            errors.append(
                f"{label}: duplicate line (lines {first[line]} and {number}): {line[:80]}"
            )
        else:
            first[line] = number
    if index.name == "MEMORY.md":
        return errors  # validate_pointers reports its repeated pointers
    pointers: dict[str, int] = {}
    pointer_lines: set[int] = set()
    for number, target in body_links(content):
        # A bullet's first link is its pointer; its description may link anywhere.
        if number in pointer_lines or not _INDEX_BULLET_RE.match(lines[number]):
            continue
        pointer_lines.add(number)
        if not target.endswith(".md"):
            continue
        if target in pointers:
            errors.append(
                f"{label}: duplicate pointer {target} (lines {pointers[target]} and {number})"
            )
        else:
            pointers[target] = number
    return errors


def validate_indexes(bundle: Path) -> list[str]:
    """MEMORY.md and every index.md hold no line twice, and an index.md no pointer twice."""
    return [
        error
        for fp in pool_files(bundle)
        if fp.name in {"MEMORY.md", "index.md"}
        for error in _repeated_line_errors(fp, fp.relative_to(bundle).as_posix())
    ]


# meiva:note
# Every finding for the pool at `bundle`, and how many `.md` files were checked.
def validate_bundle(bundle: Path, *, skip_repo_links: bool = False) -> tuple[list[str], int]:
    errors: list[str] = []
    vault = bundle
    bundle = bundle / "memory"
    errors.extend(validate_structure(bundle))
    errors.extend(validate_factchecks(bundle))
    errors.extend(validate_pointers(bundle))
    errors.extend(validate_indexes(bundle))
    md_files = pool_files(bundle)

    for fp in md_files:
        for e in validate_note(fp, vault=vault, skip_repo_links=skip_repo_links):
            errors.append(f"{fp.relative_to(bundle).as_posix()}: {e}")
    return errors, len(md_files)


# meiva:note
# The single-note rules for `notes`, staged or not: the pool check reads only what git tracks.
def validate_notes(
    notes: list[Path], bundle: Path, *, skip_repo_links: bool = False
) -> tuple[list[str], int]:
    errors: list[str] = []
    memory = (bundle / "memory").resolve()
    for note in (path.resolve() for path in notes):
        if not note.is_relative_to(memory):
            errors.append(f"{note}: not inside {memory}")
            continue
        for e in validate_note(note, vault=bundle, skip_repo_links=skip_repo_links):
            errors.append(f"{note.relative_to(memory).as_posix()}: {e}")
    return errors, len(notes)


class _BudgetRow(TypedDict):
    kind: str
    location: str
    current: int
    limit: int
    changed: bool


class _BudgetSnapshot(TypedDict):
    schema: str
    owner: str
    expected_kinds: list[str]
    provenance: dict[str, str]
    rows: list[_BudgetRow]
    unavailable: dict[str, str]


# meiva:note
# os.walk otherwise swallows unreadable children and returns a plausible partial inventory.
# An explicit snapshot must fail visibly so a consumer can label that source unavailable.
def _walk_error(error: OSError) -> None:
    raise error


def _template_provenance(
    bundle: Path,
    rows: list[_BudgetRow],
    cap: int,
    changed: list[str],
) -> dict[str, str]:
    identity = hashlib.sha256(json.dumps([rows, changed], sort_keys=True).encode()).hexdigest()
    override = "explicit override" if os.environ.get("MEIVA_MEMORY_NOTE_CAP") else "default"
    return {
        "producer": "meiva-memory-template/v1",
        "source_revision": "sha256:" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "snapshot": identity,
        "root": str(bundle),
        "changed_root": str(bundle),
        "changed_snapshot": identity,
        "inventory": "explicit filesystem traversal/non-atomic disk contents; not live Vault index",
        "units": "memory-markdown-files=files; memory-subdirectories=directories; "
        "memory-note-characters=Unicode characters",
        "effective_limits": f"MAX_FILES_PER_DIR={MAX_FILES_PER_DIR}; "
        f"MAX_SUBDIRS_PER_DIR={MAX_SUBDIRS_PER_DIR}; note_char_cap={cap} "
        f"(MEIVA_MEMORY_NOTE_CAP {override})",
    }


# meiva:note
# Standalone owners export measurements as data. The repository checker may merge this
# explicit snapshot, but cannot import a pool's code or silently discover a live Vault.
def budget_snapshot(bundle: Path, changed: list[str]) -> _BudgetSnapshot:
    if not bundle.is_absolute():
        raise ValueError("budget bundle must be an explicit absolute path")
    changed = [Path(name).as_posix() for name in changed]
    if any(Path(name).is_absolute() or ".." in Path(name).parts for name in changed):
        raise ValueError("changed paths must be relative to the Vault without parent traversal")
    rows: list[_BudgetRow] = []
    memory = bundle / "memory"
    if not memory.is_dir():
        raise ValueError(f"memory directory missing: {memory}")
    cap = note_char_cap()

    def row(kind: str, path: Path, current: int, limit: int) -> None:
        relative = path.relative_to(bundle).as_posix()
        rows.append(
            {
                "kind": kind,
                "location": path.as_posix(),
                "current": current,
                "limit": limit,
                "changed": any(
                    name == relative or name.startswith(relative + "/") for name in changed
                ),
            }
        )

    for dirpath, dirnames, filenames in os.walk(memory, onerror=_walk_error):
        directory = Path(dirpath)
        if any(part.startswith(".") for part in directory.relative_to(memory).parts):
            continue
        row(
            "memory-markdown-files",
            directory,
            sum(name.endswith(".md") and name != "index.md" for name in filenames),
            MAX_FILES_PER_DIR,
        )
        row("memory-subdirectories", directory, len(dirnames), MAX_SUBDIRS_PER_DIR)
        for name in sorted(filenames):
            if is_note_name(name):
                path = directory / name
                row("memory-note-characters", path, len(path.read_text(encoding="utf-8")), cap)
    return {
        "schema": "meizel.budgets/v1",
        "owner": "memory-template",
        "expected_kinds": [
            "memory-markdown-files",
            "memory-subdirectories",
            "memory-note-characters",
        ],
        "provenance": _template_provenance(bundle, rows, cap, changed),
        "rows": rows,
        "unavailable": {},
    }


class _Options(argparse.Namespace):
    budget_report: bool
    bundle: Path
    changed: list[str]
    file: list[Path]
    skip_repo_links: bool


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Validate a Memory pool, or report its budgets")
    parser.add_argument("--budget-report", action="store_true", help="report-only JSON snapshot")
    parser.add_argument("--bundle", type=Path, default=_BUNDLE, help="explicit Vault directory")
    parser.add_argument("--changed", nargs="*", default=[], help="changed paths relative to Vault")
    parser.add_argument(
        "--file", type=Path, action="append", default=[], help="check only this note, staged or not"
    )
    parser.add_argument(
        "--skip-repo-links", action="store_true", help="do not check links under /repos/"
    )
    args = _Options()
    _ = parser.parse_args(argv, namespace=args)
    if args.budget_report:
        print(json.dumps(budget_snapshot(args.bundle, args.changed)))
        return 0
    skip = args.skip_repo_links
    if args.file:
        errors, checked = validate_notes(args.file, args.bundle, skip_repo_links=skip)
    else:
        errors, checked = validate_bundle(args.bundle, skip_repo_links=skip)
    if checked == 0:
        print("No .md files found.", file=sys.stderr)
        return 1

    if errors:
        print(f"OKF validation failed ({len(errors)} errors):", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1

    print(f"OKF validation passed ({checked} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
