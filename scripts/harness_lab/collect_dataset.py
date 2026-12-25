"""Safely package user-supplied transcripts into an external dataset directory or ``.zip``.

Refuses to write inside the repository working tree (or any worktree sharing its git common dir)
so real transcripts can never be committed by accident.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from scripts.harness_lab.sanitize import Sanitizer
from scripts.harness_lab.transcript_dataset import (
    MANIFEST_NAME,
    MANIFEST_VERSION,
    VALID_HARNESSES,
    DatasetError,
    DatasetHarness,
    validate_relative_path,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


class PrivacyGuardError(RuntimeError):
    """Raised when ``--out`` targets a location inside the Meiva repository working tree."""


@dataclass(frozen=True, slots=True)
class CaseSpec:
    """One input transcript specification supplied to ``collect_dataset``."""

    id: str
    harness: DatasetHarness
    path: Path
    description: str
    subagents: tuple[Path, ...] = ()
    expected_min_turns: int | None = None


def _git_common_dir(repo_path: Path) -> Path | None:
    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    try:
        completed = subprocess.run(  # noqa: S603
            [
                git_bin,
                "-C",
                str(repo_path),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    raw = completed.stdout.strip()
    return Path(raw).resolve() if raw else None


def _meiva_worktree_roots(repo_root: Path) -> tuple[Path, ...]:
    roots: list[Path] = [repo_root.resolve()]
    git_bin = shutil.which("git")
    common_dir = _git_common_dir(repo_root)
    if git_bin is None or common_dir is None:
        return tuple(roots)
    try:
        completed = subprocess.run(  # noqa: S603
            [git_bin, "-C", str(repo_root), "worktree", "list", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return tuple(roots)
    for line in completed.stdout.splitlines():
        if line.startswith("worktree "):
            wt_path = Path(line[len("worktree ") :]).resolve()
            if wt_path not in roots:
                roots.append(wt_path)
    return tuple(roots)


def _nearest_existing(path: Path) -> Path:
    current = path.expanduser()
    while not current.exists() and current != current.parent:
        current = current.parent
    return current.resolve(strict=True)


def assert_outside_repo(output_path: Path, *, repo_root: Path = _REPO_ROOT) -> Path:
    """Fail closed if ``output_path`` resolves inside the Meiva repository or any of its worktrees."""
    expanded = output_path.expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    resolved = expanded.resolve(strict=False)
    for root in _meiva_worktree_roots(repo_root):
        if resolved == root or resolved.is_relative_to(root):
            raise PrivacyGuardError(
                f"Refusing to write transcript dataset inside repository tree: {resolved}"
            )
    # Also guard symlinked targets whose nearest existing parent shares the repo git common dir.
    repo_common = _git_common_dir(repo_root)
    if repo_common is not None:
        nearest = _nearest_existing(expanded)
        target_common = _git_common_dir(nearest)
        if target_common is not None and target_common == repo_common:
            raise PrivacyGuardError(
                f"Refusing to write transcript dataset inside repository worktree: {resolved}"
            )
    return resolved


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


class _CliArgs(argparse.Namespace):
    case: list[str]
    subagent: list[str]
    description: list[str]
    sanitize: bool
    out: Path

    def __init__(self) -> None:
        super().__init__()
        self.case = []
        self.subagent = []
        self.description = []
        self.sanitize = False
        self.out = Path()


def _sanitize_file(src: Path, dst: Path, sanitizer: Sanitizer) -> None:
    if src.suffix.lower() == ".jsonl":
        out_lines: list[str] = []
        with src.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = _object_of(json.loads, stripped)
                except json.JSONDecodeError:
                    out_lines.append(sanitizer.sanitize_text(stripped))
                else:
                    out_lines.append(
                        json.dumps(sanitizer.sanitize_value(parsed), ensure_ascii=False)
                    )
        _ = dst.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
        return
    text = src.read_text(encoding="utf-8", errors="replace")
    _ = dst.write_text(sanitizer.sanitize_text(text), encoding="utf-8")


def _copy_or_sanitize(src: Path, dst: Path, sanitizer: Sanitizer | None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if sanitizer is None:
        _ = shutil.copyfile(src, dst)
        return
    _sanitize_file(src, dst, sanitizer)


def _stage_one_case(
    stage_dir: Path, spec: CaseSpec, *, sanitizer: Sanitizer | None
) -> dict[str, object]:
    if not spec.id.strip() or "/" in spec.id or "\\" in spec.id or ".." in spec.id:
        raise DatasetError(f"Invalid case id: {spec.id!r}")
    if spec.harness not in VALID_HARNESSES:
        raise DatasetError(f"Unsupported harness: {spec.harness!r}")
    if not spec.path.is_file():
        raise DatasetError(f"Transcript file does not exist: {spec.path}")

    main_name = "transcript_full.jsonl" if spec.harness == "antigravity" else "main.jsonl"
    rel_main = validate_relative_path(
        f"cases/{spec.id}/{main_name}", field_name="main transcript path"
    )
    _copy_or_sanitize(spec.path, stage_dir / rel_main, sanitizer)

    sub_rels: list[str] = []
    seen_sub_names: set[str] = set()
    for sub_path in spec.subagents:
        if not sub_path.is_file():
            raise DatasetError(f"Sub-agent file does not exist: {sub_path}")
        if sub_path.name in seen_sub_names:
            raise DatasetError(
                f"Duplicate sub-agent filename {sub_path.name!r} in case {spec.id!r}"
            )
        seen_sub_names.add(sub_path.name)
        rel_sub = validate_relative_path(
            f"cases/{spec.id}/subagents/{sub_path.name}", field_name="sub-agent path"
        )
        _copy_or_sanitize(sub_path, stage_dir / rel_sub, sanitizer)
        sub_rels.append(rel_sub)

    entry: dict[str, object] = {
        "id": spec.id,
        "harness": spec.harness,
        "path": rel_main,
        "description": spec.description,
    }
    if sub_rels:
        entry["subagents"] = sub_rels
    if spec.expected_min_turns is not None:
        entry["expected_min_turns"] = spec.expected_min_turns
    return entry


def _stage_dataset(
    stage_dir: Path,
    cases: Sequence[CaseSpec],
    *,
    sanitizer: Sanitizer | None = None,
) -> dict[str, object]:
    if not cases:
        raise DatasetError("At least one --case is required")
    manifest_cases: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    for spec in cases:
        if spec.id in seen_ids:
            raise DatasetError(f"Duplicate case id: {spec.id!r}")
        seen_ids.add(spec.id)
        manifest_cases.append(_stage_one_case(stage_dir, spec, sanitizer=sanitizer))
    manifest: dict[str, object] = {"version": MANIFEST_VERSION, "cases": manifest_cases}
    _ = (stage_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def _write_zip_from_dir(stage_dir: Path, output_zip: Path) -> None:
    with tempfile.NamedTemporaryFile(
        dir=output_zip.parent, suffix=".zip.tmp", delete=False
    ) as tmp_zip:
        tmp_zip_path = Path(tmp_zip.name)
    try:
        with zipfile.ZipFile(
            tmp_zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
        ) as zf:
            for file_path in sorted(stage_dir.rglob("*")):
                if file_path.is_file():
                    zf.write(file_path, arcname=file_path.relative_to(stage_dir).as_posix())
        _ = tmp_zip_path.replace(output_zip)
    except BaseException:
        if tmp_zip_path.exists():
            tmp_zip_path.unlink()
        raise


def collect_dataset(
    cases: Sequence[CaseSpec],
    output_path: Path,
    *,
    sanitize: bool = False,
    replacements: tuple[tuple[str, str], ...] = (),
    repo_root: Path = _REPO_ROOT,
) -> Path:
    """Package ``cases`` into an external directory or ``.zip`` archive."""
    resolved_out = assert_outside_repo(output_path, repo_root=repo_root)
    sanitizer = Sanitizer(replacements=replacements) if sanitize else None
    if resolved_out.suffix.lower() == ".zip":
        resolved_out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="meiva-collect-stage-") as tmp:
            stage_dir = Path(tmp)
            _ = _stage_dataset(stage_dir, cases, sanitizer=sanitizer)
            _write_zip_from_dir(stage_dir, resolved_out)
        return resolved_out
    if resolved_out.exists() and any(resolved_out.iterdir()):
        raise DatasetError(f"Output directory is not empty: {resolved_out}")
    resolved_out.mkdir(parents=True, exist_ok=True)
    _ = _stage_dataset(resolved_out, cases, sanitizer=sanitizer)
    return resolved_out


def _parse_case_arg(raw: str) -> tuple[str, DatasetHarness, Path]:
    parts = raw.split(":", 2)
    if len(parts) != 3:
        raise DatasetError(f"--case must have format <id>:<harness>:<path>, got {raw!r}")
    case_id, harness, path_str = parts
    if harness not in VALID_HARNESSES:
        raise DatasetError(f"Invalid harness {harness!r}; expected one of {VALID_HARNESSES}")
    return case_id, harness, Path(path_str).expanduser()


def _parse_subagent_arg(raw: str) -> tuple[str, Path]:
    parts = raw.split(":", 1)
    if len(parts) != 2:
        raise DatasetError(f"--subagent must have format <case_id>:<path>, got {raw!r}")
    return parts[0], Path(parts[1]).expanduser()


def _parse_description_arg(raw: str) -> tuple[str, str]:
    parts = raw.split(":", 1)
    if len(parts) != 2:
        raise DatasetError(f"--description must have format <case_id>:<text>, got {raw!r}")
    return parts[0], parts[1]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Package transcripts into an external dataset directory or .zip archive."
    )
    _ = parser.add_argument(
        "--case",
        action="append",
        required=True,
        help="Case specification '<id>:<harness>:<path>' (repeatable).",
    )
    _ = parser.add_argument(
        "--subagent",
        action="append",
        default=[],
        help="Attach a sub-agent file '<case_id>:<path>' (repeatable).",
    )
    _ = parser.add_argument(
        "--description",
        action="append",
        default=[],
        help="Case description '<case_id>:<text>' (repeatable).",
    )
    _ = parser.add_argument(
        "--sanitize",
        action="store_true",
        help="Sanitize JSONL transcripts deterministically with sanitize.py.",
    )
    _ = parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Output .zip file or empty directory (must be outside the repository).",
    )
    args = parser.parse_args(argv, namespace=_CliArgs())

    subagents_by_id: dict[str, list[Path]] = {}
    for raw_sub in args.subagent:
        cid, spath = _parse_subagent_arg(raw_sub)
        subagents_by_id.setdefault(cid, []).append(spath)

    desc_by_id: dict[str, str] = {}
    for raw_desc in args.description:
        cid, text = _parse_description_arg(raw_desc)
        desc_by_id[cid] = text

    specs: list[CaseSpec] = []
    for raw_case in args.case:
        cid, harness, path = _parse_case_arg(raw_case)
        specs.append(
            CaseSpec(
                id=cid,
                harness=harness,
                path=path,
                description=desc_by_id.get(cid, f"Collected {harness} transcript case."),
                subagents=tuple(subagents_by_id.get(cid, ())),
            )
        )

    out = collect_dataset(specs, args.out, sanitize=args.sanitize)
    size_mb = out.stat().st_size / (1024 * 1024) if out.is_file() else 0.0
    print(f"Collected {len(specs)} case(s) to {out} ({size_mb:.2f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
