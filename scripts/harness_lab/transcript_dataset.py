"""Dataset loader for external transcript stress benchmarks.

Loads a dataset from either a local directory containing ``manifest.json`` or a ``.zip`` archive
(unpacked safely into a temporary directory with zip-slip, symlink, and size guards and cleaned up
automatically when the context manager exits).
"""

from __future__ import annotations

import json
import stat
import tempfile
import zipfile
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, TypeGuard

DATASET_ENV_VAR = "MEIVA_TRANSCRIPT_DATASET"
MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
VALID_HARNESSES = ("claude_code", "antigravity", "codex")
MAX_ZIP_MEMBERS = 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB

_ALLOWED_MANIFEST_KEYS = frozenset({"version", "cases"})
_ALLOWED_CASE_KEYS = frozenset(
    {"id", "harness", "path", "description", "subagents", "expected_min_turns"}
)

type DatasetHarness = Literal["claude_code", "antigravity", "codex"]


class DatasetError(ValueError):
    """Raised when a transcript dataset archive or manifest is invalid or unsafe."""


@dataclass(frozen=True, slots=True)
class TranscriptCase:
    """One validated transcript case resolved against an unpacked dataset root."""

    id: str
    harness: DatasetHarness
    path: Path
    rel_path: str
    description: str
    subagents: tuple[Path, ...] = ()
    subagent_rel_paths: tuple[str, ...] = ()
    expected_min_turns: int | None = None


@dataclass(frozen=True, slots=True)
class LoadedDataset:
    """Validated dataset root and its ordered transcript cases."""

    root: Path
    cases: tuple[TranscriptCase, ...]
    source_is_archive: bool


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_raw_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _is_harness(value: object) -> TypeGuard[DatasetHarness]:
    return isinstance(value, str) and value in VALID_HARNESSES


def validate_relative_path(raw: object, *, field_name: str) -> str:
    """Validate that ``raw`` is a safe, normalized, relative POSIX path."""
    if not isinstance(raw, str) or not raw:
        raise DatasetError(f"{field_name} must be a non-empty string")
    if "\x00" in raw or "\\" in raw:
        raise DatasetError(f"{field_name} contains forbidden separator or NUL: {raw!r}")
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha()):
        raise DatasetError(f"{field_name} must be relative, not absolute: {raw!r}")
    posix = PurePosixPath(raw)
    if posix.is_absolute():
        raise DatasetError(f"{field_name} must be relative: {raw!r}")
    if not posix.parts:
        raise DatasetError(f"{field_name} must name a file: {raw!r}")
    for part in posix.parts:
        if part in ("", ".", ".."):
            raise DatasetError(f"{field_name} contains disallowed path segment {part!r}: {raw!r}")
    normalized = posix.as_posix()
    if normalized != raw:
        raise DatasetError(f"{field_name} must be normalized relative POSIX path: {raw!r}")
    return normalized


def _resolve_inside(root: Path, rel_path: str, *, field_name: str) -> Path:
    root_resolved = root.resolve(strict=True)
    candidate = root_resolved / rel_path
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise DatasetError(f"{field_name} does not exist: {rel_path!r}") from error
    if not resolved.is_relative_to(root_resolved):
        raise DatasetError(f"{field_name} escapes dataset root: {rel_path!r}")
    if not resolved.is_file():
        raise DatasetError(f"{field_name} must be a regular file: {rel_path!r}")
    return resolved


def _parse_case_id(raw: object, prefix: str) -> str:
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise DatasetError(f"{prefix}.id must be a non-empty trimmed string")
    if "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
        raise DatasetError(f"{prefix}.id contains forbidden path characters: {raw!r}")
    return raw


def _parse_subagents(
    root: Path, raw: object, prefix: str
) -> tuple[tuple[str, ...], tuple[Path, ...]]:
    if raw is None:
        return (), ()
    if not _is_raw_list(raw):
        raise DatasetError(f"{prefix}.subagents must be a list of relative paths")
    rels: list[str] = []
    paths: list[Path] = []
    for sub_idx, raw_sub in enumerate(raw):
        sub_rel = validate_relative_path(raw_sub, field_name=f"{prefix}.subagents[{sub_idx}]")
        rels.append(sub_rel)
        paths.append(_resolve_inside(root, sub_rel, field_name=f"{prefix}.subagents[{sub_idx}]"))
    return tuple(rels), tuple(paths)


def _parse_min_turns(raw: object, prefix: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise DatasetError(f"{prefix}.expected_min_turns must be an integer")
    if raw < 0:
        raise DatasetError(f"{prefix}.expected_min_turns must be non-negative")
    return raw


def _parse_case(root: Path, raw: object, index: int) -> TranscriptCase:
    prefix = f"cases[{index}]"
    if not _is_raw_dict(raw):
        raise DatasetError(f"{prefix} must be a JSON object")
    keys = {str(k): v for k, v in raw.items()}
    unknown = sorted(keys.keys() - _ALLOWED_CASE_KEYS)
    if unknown:
        raise DatasetError(f"{prefix} has unexpected keys: {unknown}")

    case_id = _parse_case_id(keys.get("id"), prefix)
    harness = keys.get("harness")
    if not _is_harness(harness):
        raise DatasetError(f"{prefix}.harness must be one of {VALID_HARNESSES}, got {harness!r}")
    rel_path = validate_relative_path(keys.get("path"), field_name=f"{prefix}.path")
    resolved_path = _resolve_inside(root, rel_path, field_name=f"{prefix}.path")
    description = keys.get("description")
    if not isinstance(description, str) or not description.strip():
        raise DatasetError(f"{prefix}.description must be a non-empty string")
    subagent_rels, subagent_paths = _parse_subagents(root, keys.get("subagents"), prefix)
    expected_min_turns = _parse_min_turns(keys.get("expected_min_turns"), prefix)
    return TranscriptCase(
        id=case_id,
        harness=harness,
        path=resolved_path,
        rel_path=rel_path,
        description=description,
        subagents=subagent_paths,
        subagent_rel_paths=subagent_rels,
        expected_min_turns=expected_min_turns,
    )


def parse_manifest(root: Path) -> tuple[TranscriptCase, ...]:
    """Read and strictly validate ``manifest.json`` under ``root``."""
    manifest_path = _resolve_inside(root, MANIFEST_NAME, field_name=MANIFEST_NAME)
    try:
        parsed = _object_of(json.loads, manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise DatasetError(f"Failed to parse {MANIFEST_NAME}: {error}") from error
    if not _is_raw_dict(parsed):
        raise DatasetError(f"{MANIFEST_NAME} must be a JSON object")
    top = {str(k): v for k, v in parsed.items()}
    unknown = sorted(top.keys() - _ALLOWED_MANIFEST_KEYS)
    if unknown:
        raise DatasetError(f"{MANIFEST_NAME} has unexpected top-level keys: {unknown}")
    if "version" in top:
        version = top["version"]
        if isinstance(version, bool) or version != MANIFEST_VERSION:
            raise DatasetError(
                f"{MANIFEST_NAME}.version must be {MANIFEST_VERSION}, got {version!r}"
            )
    raw_cases = top.get("cases")
    if not _is_raw_list(raw_cases) or not raw_cases:
        raise DatasetError(f"{MANIFEST_NAME}.cases must be a non-empty list")

    cases: list[TranscriptCase] = []
    seen_ids: set[str] = set()
    for idx, raw_case in enumerate(raw_cases):
        case = _parse_case(root, raw_case, idx)
        if case.id in seen_ids:
            raise DatasetError(f"Duplicate case id in {MANIFEST_NAME}: {case.id!r}")
        seen_ids.add(case.id)
        cases.append(case)
    return tuple(cases)


def _is_symlink_info(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def _validate_zip_member(info: zipfile.ZipInfo, target_root: Path) -> tuple[bool, Path]:
    name = info.filename
    if _is_symlink_info(info):
        raise DatasetError(f"Archive contains forbidden symlink entry: {name!r}")
    if info.is_dir():
        trimmed = name.rstrip("/")
        rel = validate_relative_path(trimmed, field_name="archive directory")
        dest = (target_root / rel).resolve()
        if not dest.is_relative_to(target_root):
            raise DatasetError(f"Archive directory escapes extraction root: {name!r}")
        return True, dest
    rel = validate_relative_path(name, field_name="archive member")
    dest = (target_root / rel).resolve()
    if not dest.is_relative_to(target_root):
        raise DatasetError(f"Archive member escapes extraction root: {name!r}")
    return False, dest


def safe_extract_zip(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_members: int = MAX_ZIP_MEMBERS,
    max_total_bytes: int = MAX_ZIP_UNCOMPRESSED_BYTES,
) -> Path:
    """Safely extract a ``.zip`` dataset into ``dest_dir``, failing closed on traversal/symlinks."""
    if not archive_path.is_file():
        raise DatasetError(f"Dataset archive does not exist: {archive_path}")
    target_root = dest_dir.resolve(strict=True)
    total_written = 0
    try:
        zf = zipfile.ZipFile(archive_path, "r")
    except zipfile.BadZipFile as error:
        raise DatasetError(f"Dataset archive is not a valid zip file: {archive_path}") from error
    with zf:
        infos = zf.infolist()
        if len(infos) > max_members:
            raise DatasetError(f"Archive exceeds max member count ({len(infos)} > {max_members})")
        seen_files: set[Path] = set()
        for info in infos:
            is_dir, dest = _validate_zip_member(info, target_root)
            if info.file_size < 0:
                raise DatasetError(f"Archive member has negative size: {info.filename!r}")
            if is_dir:
                dest.mkdir(parents=True, exist_ok=True)
                continue
            if dest in seen_files:
                raise DatasetError(f"Archive contains duplicate entry: {info.filename!r}")
            seen_files.add(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as out:
                while chunk := src.read(64 * 1024):
                    total_written += len(chunk)
                    if total_written > max_total_bytes:
                        raise DatasetError(
                            f"Archive exceeds max extracted size ({max_total_bytes} bytes)"
                        )
                    _ = out.write(chunk)
    return target_root


def resolve_dataset_source(
    dataset: str | Path | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve dataset location from explicit argument or ``MEIVA_TRANSCRIPT_DATASET``."""
    if dataset is not None:
        raw = str(dataset).strip()
        if not raw:
            raise DatasetError("Dataset path must not be empty")
        return Path(raw).expanduser()
    if environ is not None:
        env_val = environ.get(DATASET_ENV_VAR, "").strip()
        if env_val:
            return Path(env_val).expanduser()
    return None


@contextmanager
def load_dataset(
    source: Path,
    *,
    max_members: int = MAX_ZIP_MEMBERS,
    max_total_bytes: int = MAX_ZIP_UNCOMPRESSED_BYTES,
) -> Generator[LoadedDataset]:
    """Load a transcript dataset from a directory or ``.zip`` archive with automatic cleanup."""
    if not source.exists():
        raise DatasetError(f"Dataset path does not exist: {source}")
    if source.is_dir():
        root = source.resolve(strict=True)
        cases = parse_manifest(root)
        yield LoadedDataset(root=root, cases=cases, source_is_archive=False)
        return
    if source.is_file() and source.suffix.lower() == ".zip":
        with tempfile.TemporaryDirectory(prefix="meiva-transcript-dataset-") as tmp_dir:
            root = safe_extract_zip(
                source,
                Path(tmp_dir),
                max_members=max_members,
                max_total_bytes=max_total_bytes,
            )
            cases = parse_manifest(root)
            yield LoadedDataset(root=root, cases=cases, source_is_archive=True)
        return
    raise DatasetError(f"Dataset must be a directory or .zip archive: {source}")
