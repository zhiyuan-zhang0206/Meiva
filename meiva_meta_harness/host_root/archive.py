"""Deterministic release archive builder matching `host_root.staging` verification."""

from __future__ import annotations

import gzip
import io
import re
import shutil
import subprocess
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import DeployOperation, ProcessKind, deploy_timeout_s
from base.native_process.code_version import first_parent_count
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord, release_id_of
from meiva_meta_harness.host.git.gitenv import git_env

_FULL_HEX_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
_EXPLICIT_RELEASE_ID = re.compile(r"^rel-[0-9a-fA-F]{10}$")

type ArchiveGitRunner = Callable[[Path, list[str]], subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True)
class ReleaseArchive:
    """Metadata and file path for a packaged release `.tar.gz` archive."""

    sha: str
    release_id: str
    path: Path
    code_version: int
    committed_at: str


def default_archive_git(repo: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a bounded git subprocess with the deployment child environment."""
    kind = ProcessKind.DEPLOY_CHILD
    return run_bounded(
        kind,
        argv,
        deploy_timeout_s(DeployOperation.GIT),
        cwd=repo,
        env=git_env(child_environment(kind)),
        capture_output=True,
        text=True,
    )


def _run_checked(repo: Path, argv: list[str], run_git: ArchiveGitRunner) -> str:
    result = run_git(repo, argv)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit={result.returncode}"
        raise RuntimeError(f"git command failed ({' '.join(argv)}): {detail}")
    return result.stdout.strip()


def _resolve_commit_sha(repo_path: Path, ref: str, run_git: ArchiveGitRunner) -> str:
    cleaned = ref.strip()
    if not cleaned:
        raise ValueError("ref must be non-empty")
    sha = _run_checked(
        repo_path, ["git", "rev-parse", "--verify", f"{cleaned}^{{commit}}"], run_git
    )
    if not _FULL_HEX_SHA.fullmatch(sha):
        raise ValueError(f"Expected 40-char commit SHA for ref {cleaned!r}, got {sha!r}")
    return sha.lower()


def resolve_release_ref(
    ref: str,
    *,
    repo_path: Path | None = None,
    run_git: ArchiveGitRunner = default_archive_git,
) -> tuple[str, str | None]:
    """Resolve `(release_id, sha)` without archiving; `sha` is None only for `rel-<10hex>`."""
    cleaned = ref.strip()
    if not cleaned:
        raise ValueError("ref must be non-empty")
    if repo_path is not None:
        sha = _resolve_commit_sha(repo_path.resolve(), cleaned, run_git)
        return release_id_of(sha), sha
    if _FULL_HEX_SHA.fullmatch(cleaned):
        sha = cleaned.lower()
        return release_id_of(sha), sha
    if _EXPLICIT_RELEASE_ID.fullmatch(cleaned):
        return cleaned.lower(), None
    raise ValueError(
        "--activate-only without --repo requires a 40-char commit SHA or rel-<10hex>, "
        f"got {cleaned!r}"
    )


def _commit_timestamp_utc(repo_path: Path, sha: str, run_git: ArchiveGitRunner) -> datetime:
    raw = _run_checked(repo_path, ["git", "show", "-s", "--format=%cI", sha], run_git)
    if not raw:
        raise ValueError(f"Missing commit timestamp for {sha}")
    try:
        return datetime.fromisoformat(raw).astimezone(UTC)
    except ValueError as exc:
        raise ValueError(f"Invalid commit timestamp for {sha}: {raw!r}") from exc


def _append_release_record(tar_path: Path, record: ReleaseRecord, *, mtime: int) -> None:
    payload = record.to_json().encode("utf-8")
    info = tarfile.TarInfo(name=RELEASE_RECORD)
    info.size = len(payload)
    info.mode = 0o644
    info.mtime = mtime
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    with tarfile.open(tar_path, mode="a") as tf:
        tf.addfile(info, io.BytesIO(payload))


def _gzip_deterministic(src_path: Path, dst_path: Path) -> None:
    with (
        src_path.open("rb") as src,
        dst_path.open("wb") as raw_dst,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_dst, mtime=0) as gz_dst,
    ):
        shutil.copyfileobj(src, gz_dst)


def build_release_archive(
    repo_path: Path,
    ref: str = "HEAD",
    output_path: Path | None = None,
    *,
    run_git: ArchiveGitRunner = default_archive_git,
) -> ReleaseArchive:
    """Pack a git commit into a deterministic `.tar.gz` containing `.meiva-release.json` at root."""
    if output_path is None:
        raise ValueError("output_path is required")
    resolved_repo = repo_path.resolve()
    sha = _resolve_commit_sha(resolved_repo, ref, run_git)
    release_id = release_id_of(sha)
    code_version = first_parent_count(resolved_repo, sha, run_git=run_git)
    committed_dt = _commit_timestamp_utc(resolved_repo, sha, run_git)
    committed_at = committed_dt.isoformat()
    record = ReleaseRecord(commit=sha, code_version=code_version, committed_at=committed_at)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    raw_tar = output_path.parent / f".{output_path.name}.raw.tar"
    temp_gz = output_path.parent / f".{output_path.name}.tmp.gz"
    try:
        _ = _run_checked(
            resolved_repo,
            ["git", "archive", "--format=tar", "--output", str(raw_tar), sha],
            run_git,
        )
        _append_release_record(raw_tar, record, mtime=int(committed_dt.timestamp()))
        _gzip_deterministic(raw_tar, temp_gz)
        _ = temp_gz.replace(output_path)
    except BaseException:
        temp_gz.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        raise
    finally:
        raw_tar.unlink(missing_ok=True)

    return ReleaseArchive(
        sha=sha,
        release_id=release_id,
        path=output_path,
        code_version=code_version,
        committed_at=committed_at,
    )


__all__ = [
    "ArchiveGitRunner",
    "ReleaseArchive",
    "build_release_archive",
    "default_archive_git",
    "resolve_release_ref",
]
