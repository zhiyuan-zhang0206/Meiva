"""Release storage in a bare `deploy.git`: parentless synthetic release commits and bundles.

A release is one parentless commit at `refs/meiva/releases/<release_id>` holding the tracked tree
of a source commit plus `.meiva-release.json`. It is built with a throwaway index, so the source
checkout is never touched, and `repack -a` makes the store self-contained, so no source history
travels. A bundle of one release is a full copy; with a base release it is a small delta.
"""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from base.host.env.lifecycle import child_environment
from base.host.env.process_lifecycle import DeployOperation, ProcessKind
from base.native_process.loaded_commit import ReleaseRecord

from .contracts import SubprocessRunner, validate_release_id

RELEASE_REF_PREFIX: Final[str] = "refs/meiva/releases/"
_MARKER: Final[str] = ".meiva-release.json"


@dataclass(frozen=True)
class BundleInfo:
    path: Path
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class StagedBundles:
    full: BundleInfo
    delta: BundleInfo | None


def release_ref(release_id: str) -> str:
    return RELEASE_REF_PREFIX + validate_release_id(release_id)


def _git(
    run: SubprocessRunner,
    repo: Path,
    args: Sequence[str],
    *,
    env: dict[str, str] | None = None,
) -> str:
    rc, output = run(["git", "--git-dir", str(repo), *args], env, operation=DeployOperation.GIT)
    if rc != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed in {repo} (rc={rc}): {output.strip()}")
    return output.strip()


def _has_ref(run: SubprocessRunner, repo: Path, ref: str) -> bool:
    rc, _ = run(
        ["git", "--git-dir", str(repo), "rev-parse", "--verify", "--quiet", ref],
        None,
        operation=DeployOperation.GIT,
    )
    return rc == 0


def ensure_deploy_repo(host_home: Path, run: SubprocessRunner) -> Path:
    repo = host_home / "deploy.git"
    if not (repo / "HEAD").is_file():
        repo.mkdir(parents=True, exist_ok=True)
        rc, output = run(
            ["git", "init", "--bare", "--quiet", str(repo)], None, operation=DeployOperation.GIT
        )
        if rc != 0:
            raise RuntimeError(f"git init failed for {repo}: {output.strip()}")
    return repo


def _bundle(run: SubprocessRunner, repo: Path, out: Path, refs: Sequence[str]) -> BundleInfo:
    _ = _git(run, repo, ["bundle", "create", str(out), *refs])
    data = out.read_bytes()
    return BundleInfo(out, hashlib.sha256(data).hexdigest(), len(data))


def stage_controller_git_bundles(
    repo_path: Path,
    controller_home: Path,
    *,
    release_id: str,
    commit_sha: str,
    release_record: ReleaseRecord,
    base_release_id: str | None,
    out_dir: Path,
    run: SubprocessRunner,
) -> StagedBundles:
    """Store the release commit in the controller's `deploy.git` and write its bundles."""
    store = ensure_deploy_repo(controller_home, run)
    out_dir.mkdir(parents=True, exist_ok=True)
    ref = release_ref(release_id)
    if not _has_ref(run, store, ref):
        rc, objects = run(
            [
                "git",
                "-C",
                str(repo_path),
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                "objects",
            ],
            None,
            operation=DeployOperation.GIT,
        )
        if rc != 0:
            raise RuntimeError(f"cannot locate the object store of {repo_path}: {objects.strip()}")
        objects = objects.strip()
        marker_file = out_dir / f"{release_id}.{_MARKER}"
        marker_file.write_text(release_record.to_json(), encoding="utf-8")
        index = out_dir / f"{release_id}.index"
        stamp = release_record.committed_at
        facts = {
            "GIT_INDEX_FILE": str(index),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
            "GIT_AUTHOR_NAME": "meiva-release",
            "GIT_AUTHOR_EMAIL": "release@meiva.invalid",
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_NAME": "meiva-release",
            "GIT_COMMITTER_EMAIL": "release@meiva.invalid",
            "GIT_COMMITTER_DATE": stamp,
        }
        env = child_environment(ProcessKind.DEPLOY_CHILD, launch_facts=facts)
        try:
            _ = _git(run, store, ["read-tree", commit_sha], env=env)
            blob = _git(run, store, ["hash-object", "-w", str(marker_file)], env=env)
            _ = _git(
                run,
                store,
                ["update-index", "--add", "--cacheinfo", f"100644,{blob},{_MARKER}"],
                env=env,
            )
            tree = _git(run, store, ["write-tree"], env=env)
            commit = _git(run, store, ["commit-tree", tree, "-m", f"release {release_id}"], env=env)
            _ = _git(run, store, ["update-ref", ref, commit])
            _ = _git(
                run,
                store,
                ["repack", "-a", "-d", "-q"],
                env=child_environment(
                    ProcessKind.DEPLOY_CHILD,
                    launch_facts={"GIT_ALTERNATE_OBJECT_DIRECTORIES": objects},
                ),
            )
        finally:
            index.unlink(missing_ok=True)
            marker_file.unlink(missing_ok=True)
    full = _bundle(run, store, out_dir / f"{release_id}.full.bundle", [ref])
    delta: BundleInfo | None = None
    if base_release_id is not None and _has_ref(run, store, release_ref(base_release_id)):
        base = release_ref(base_release_id)
        delta = _bundle(
            run, store, out_dir / f"{release_id}.from-{base_release_id}.bundle", [ref, f"^{base}"]
        )
    return StagedBundles(full=full, delta=delta)


def fetch_and_materialize_worktree(
    host_home: Path, *, bundle_path: Path, release_id: str, run: SubprocessRunner
) -> Path:
    """Fetch a bundle into the host's `deploy.git` and check the release out as a worktree."""
    repo = ensure_deploy_repo(host_home, run)
    ref = release_ref(release_id)
    _ = _git(run, repo, ["fetch", "--quiet", str(bundle_path), f"{ref}:{ref}"])
    target = host_home / "deploy-artifacts" / "worktrees" / release_id
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = _git(run, repo, ["worktree", "add", "--detach", "--quiet", str(target), ref])
    return target


def diff_release_paths(
    host_home: Path, *, previous_release_id: str | None, release_id: str, run: SubprocessRunner
) -> tuple[str, ...] | None:
    """Paths that differ between two releases, or None when there is nothing to diff against."""
    repo = host_home / "deploy.git"
    if previous_release_id is None or not (repo / "HEAD").is_file():
        return None
    previous = release_ref(previous_release_id)
    target = release_ref(release_id)
    if not _has_ref(run, repo, previous) or not _has_ref(run, repo, target):
        return None
    out = _git(run, repo, ["diff", "--name-only", previous, target])
    return tuple(line for line in out.splitlines() if line)


def remove_release_worktree(host_home: Path, release_id: str, run: SubprocessRunner) -> None:
    repo = host_home / "deploy.git"
    shutil.rmtree(host_home / "deploy-artifacts" / "worktrees" / release_id, ignore_errors=True)
    if (repo / "HEAD").is_file():
        _ = _git(run, repo, ["worktree", "prune"])
        rc, _output = run(
            ["git", "--git-dir", str(repo), "update-ref", "-d", release_ref(release_id)],
            None,
            operation=DeployOperation.GIT,
        )
        _ = rc
