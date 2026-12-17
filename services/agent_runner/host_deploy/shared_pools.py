"""Immutable per-host dependency and web-build pools shared by every release tree.

Pools live under `<host_home>/shared/` and are keyed by the hash of their inputs, so releases
that do not change a lockfile or `ui/web` reuse the previous result instead of rebuilding.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from .contracts import SubprocessRunner
from .deploy_inputs import tree_digest

_WEB_MARKER: Final[str] = ".meiva-web-build"
_POOLS: Final[tuple[str, ...]] = ("venvs", "node_modules", "web-builds")


def _digest(paths: Sequence[Path]) -> str:
    sha = hashlib.sha256()
    for path in paths:
        sha.update(path.name.encode() + b"\0" + path.read_bytes())
    return sha.hexdigest()[:16]


def _pool(host_home: Path, kind: str) -> Path:
    path = host_home / "shared" / kind
    path.mkdir(parents=True, exist_ok=True)
    return path


def _link(link: Path, target: Path) -> None:
    if link.is_symlink() or link.is_file():
        link.unlink()
    elif link.exists():
        shutil.rmtree(link)
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(os.path.relpath(target, link.parent))


def ensure_shared_venv(
    host_home: Path, release_dir: Path, *, python_bin: Path, run: SubprocessRunner
) -> bool:
    """Link `<release>/.venv` to the pooled venv for this lock; True when it was already built."""
    key = _digest([release_dir / "pyproject.toml", release_dir / "uv.lock"])
    venv = _pool(host_home, "venvs") / key
    hit = (venv / "bin" / "python").exists()
    if not hit:
        staging = venv.with_name(f".tmp-{key}-{os.getpid()}")
        shutil.rmtree(staging, ignore_errors=True)
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(staging)}
        rc, output = run(
            [
                "uv",
                "sync",
                "--frozen",
                "--no-install-project",
                "--no-dev",
                "--python",
                str(python_bin),
            ],
            env,
            cwd=release_dir,
        )
        if rc != 0:
            shutil.rmtree(staging, ignore_errors=True)
            raise RuntimeError(f"uv sync failed (rc={rc}): {output.strip()[-400:]}")
        shutil.rmtree(venv, ignore_errors=True)
        staging.replace(venv)
    _link(release_dir / ".venv", venv)
    return hit


def ensure_shared_node_modules(
    host_home: Path, release_dir: Path, *, pnpm_bin: str, run: SubprocessRunner
) -> bool:
    web = release_dir / "ui" / "web"
    key = _digest([web / "package.json", web / "pnpm-lock.yaml"])
    modules = _pool(host_home, "node_modules") / key
    hit = modules.is_dir()
    if not hit:
        staging = modules.with_name(f".tmp-{key}-{os.getpid()}")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        for name in ("package.json", "pnpm-lock.yaml"):
            _ = shutil.copy2(web / name, staging / name)
        rc, output = run(
            [pnpm_bin, "install", "--frozen-lockfile", "--prefer-offline"], None, cwd=staging
        )
        if rc != 0:
            shutil.rmtree(staging, ignore_errors=True)
            raise RuntimeError(f"pnpm install failed (rc={rc}): {output.strip()[-400:]}")
        (staging / "node_modules").replace(modules)
        shutil.rmtree(staging, ignore_errors=True)
    _link(web / "node_modules", modules)
    return hit


def _clone_tree(src: Path, dst: Path, run: SubprocessRunner) -> None:
    shutil.rmtree(dst, ignore_errors=True)
    if sys.platform == "darwin":
        rc, _ = run(["cp", "-Rc", str(src), str(dst)], None)
        if rc == 0:
            return
        shutil.rmtree(dst, ignore_errors=True)
    _ = shutil.copytree(src, dst, symlinks=True)


def _rewrite_server_paths(next_dir: Path, web_root: Path) -> None:
    """Point the absolute paths Next.js records at this release's `ui/web`."""
    manifest = next_dir / "required-server-files.json"
    if not manifest.is_file():
        return
    loaded = object_of(json.loads, manifest.read_text(encoding="utf-8"))
    if not is_object_dict(loaded):
        return
    data = loaded
    root = str(web_root.resolve())
    if "appDir" in data:
        data["appDir"] = root
    if "outputFileTracingRoot" in data:
        data["outputFileTracingRoot"] = root
    config = data.get("config")
    if is_object_dict(config):
        for key in ("outputFileTracingRoot", "distDirRoot", "repoRoot"):
            if key in config:
                config[key] = root
    _ = manifest.write_text(json.dumps(data), encoding="utf-8")


def ensure_web_build(
    host_home: Path,
    release_dir: Path,
    *,
    pnpm_bin: str,
    run: SubprocessRunner,
    force_rebuild: bool = False,
) -> bool:
    """Provide `<release>/ui/web/.next`, from the pool when the web inputs are unchanged."""
    web = release_dir / "ui" / "web"
    key = tree_digest(web)[:16]
    pooled = _pool(host_home, "web-builds") / key / ".next"
    hit = (pooled / "BUILD_ID").is_file() and not force_rebuild
    if hit:
        _clone_tree(pooled, web / ".next", run)
        _rewrite_server_paths(web / ".next", web)
    else:
        rc, output = run([pnpm_bin, "--dir", str(web), "build"], None, cwd=release_dir)
        if rc != 0 or not (web / ".next" / "BUILD_ID").is_file():
            raise RuntimeError(f"web build failed (rc={rc}): {output.strip()[-400:]}")
        shutil.rmtree(web / ".next" / "cache", ignore_errors=True)
        shutil.rmtree(pooled.parent, ignore_errors=True)
        pooled.parent.mkdir(parents=True)
        _clone_tree(web / ".next", pooled, run)
    _ = (web / _WEB_MARKER).write_text(key, encoding="utf-8")
    return hit


def prune_shared_pools(host_home: Path, protected_releases: Sequence[Path]) -> tuple[str, ...]:
    """Delete pool entries no protected release uses; returns the removed `kind/name` entries."""
    used: dict[str, set[str]] = {kind: set() for kind in _POOLS}
    for release in protected_releases:
        for kind, link in (
            ("venvs", release / ".venv"),
            ("node_modules", release / "ui/web/node_modules"),
        ):
            if link.is_symlink():
                used[kind].add(link.resolve().name)
        marker = release / "ui" / "web" / _WEB_MARKER
        if marker.is_file():
            used["web-builds"].add(marker.read_text(encoding="utf-8").strip())
    removed: list[str] = []
    for kind in _POOLS:
        root = host_home / "shared" / kind
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if entry.name not in used[kind]:
                shutil.rmtree(entry, ignore_errors=True)
                removed.append(f"{kind}/{entry.name}")
    return tuple(removed)
