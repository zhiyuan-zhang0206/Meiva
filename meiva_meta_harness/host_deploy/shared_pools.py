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
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final, Literal

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import GATEWAY_URL_ENV
from base.host.env.harness_binaries import harness_unit_path
from base.host.env.process_lifecycle import DeployOperation, ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord

from .config import LocalDeployConfig
from .contracts import SubprocessRunner
from .deploy_inputs import tree_digest

_WEB_MARKER: Final[str] = ".meiva-web-build"
_POOLS: Final[tuple[str, ...]] = ("node_modules", "web-builds")


def _digest(paths: Sequence[Path]) -> str:
    sha = hashlib.sha256()
    for path in paths:
        sha.update(path.name.encode() + b"\0" + path.read_bytes())
    return sha.hexdigest()[:16]


def _node_inputs(web: Path) -> list[Path]:
    """Every file `pnpm install` reads: manifest, lockfile, workspace settings and patches."""
    names = ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", ".npmrc")
    found = [web / name for name in names if (web / name).is_file()]
    patches = web / "scripts" / "patches"
    if patches.is_dir():
        found.extend(sorted(p for p in patches.rglob("*") if p.is_file()))
    return found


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


def _build_environment(
    *,
    user_home: Path,
    host_home: Path | None,
    meiva_home: Path | None,
    extra_path: str | None,
    bin_dirs: Sequence[Path],
    facts: Mapping[str, str],
) -> dict[str, str]:
    path = harness_unit_path(
        leading=[*(str(path) for path in bin_dirs), extra_path or os.environ.get("PATH", "")],
        home=user_home,
        what="deploy build environment",
    )
    homes = ProcessHomes.from_environment(os.environ, user_home=user_home.resolve())
    if host_home is not None:
        homes = replace(homes, host_home=host_home.resolve())
    if meiva_home is not None:
        homes = replace(homes, meiva_home=meiva_home.resolve())
    return process_environment(
        ProcessKind.DEPLOY_CHILD,
        environ={**os.environ, "PATH": path},
        homes=homes,
        launch_facts=facts,
    )


def install_unit_venv(
    *,
    source: Path,
    release_dir: Path,
    unit: Literal["meiva-meta-harness", "meiva-harness"],
    config: LocalDeployConfig,
    homes: ProcessHomes,
    run: SubprocessRunner,
    expected_sha: str | None = None,
) -> ReleaseRecord:
    """Install one frozen wheel selection at its permanent path and read its build record."""
    venv = release_dir / ".venv"
    facts = {"UV_PROJECT_ENVIRONMENT": str(venv)}
    if config.uv_cache_dir is not None:
        facts["UV_CACHE_DIR"] = str(config.uv_cache_dir)
    path = harness_unit_path(
        leading=(str(config.uv_bin.parent), config.extra_path),
        home=homes.user_home,
        what="deploy build environment",
    )
    env = process_environment(
        ProcessKind.DEPLOY_CHILD,
        environ={**os.environ, **config.env, "PATH": path},
        homes=homes,
        launch_facts=facts,
    )
    code, output = run(
        [
            str(config.uv_bin),
            "sync",
            "--project",
            str(source),
            "--package",
            unit,
            "--frozen",
            "--no-default-groups",
            "--no-editable",
            "--compile-bytecode",
            "--python",
            str(config.python_bin),
            "--reinstall-package",
            unit,
            "--reinstall-package",
            "meiva-sdk",
        ],
        env,
        cwd=source,
        operation=DeployOperation.UV_PNPM,
    )
    if code:
        raise RuntimeError(f"{unit} uv sync failed (exit={code}): {output.strip()}")
    code, output = run(
        [
            str(venv / "bin/python"),
            "-I",
            "-B",
            "-c",
            "from base.native_process.loaded_commit import LoadedCommit, read_release_record; "
            "print(read_release_record(LoadedCommit.capture().source_root).to_json(), end='')",
        ],
        env,
        cwd=release_dir,
        operation=DeployOperation.PREFLIGHT,
    )
    if code:
        raise RuntimeError(f"{unit} wheel preflight failed (exit={code}): {output.strip()}")
    record = ReleaseRecord.parse(output, origin=str(venv))
    if expected_sha is not None and record.commit != expected_sha:
        raise ValueError(f"Installed {unit} commit {record.commit} != {expected_sha}")
    _ = (release_dir / RELEASE_RECORD).write_text(record.to_json(), encoding="utf-8")
    return record


def web_env(
    *,
    pnpm_bin: Path | str,
    node_bin: Path | None,
    extra_path: str | None,
    user_home: Path,
    host_home: Path | None = None,
    meiva_home: Path | None = None,
    gateway_port: int,
    single_origin: bool = False,
    turbopack_root: Path | None = None,
) -> dict[str, str]:
    """Build the pnpm child environment including the web build launch facts."""
    pnpm_path = Path(pnpm_bin)
    facts = {
        "NODE_ENV": "production",
        "NEXT_TELEMETRY_DISABLED": "1",
        GATEWAY_URL_ENV: f"http://127.0.0.1:{gateway_port}",
    }
    if single_origin:
        # An empty gateway port makes every page call its own origin, whatever host reaches it.
        facts["NEXT_PUBLIC_GATEWAY_PORT"] = ""
    if turbopack_root is not None:
        facts["MEIVA_TURBOPACK_ROOT"] = str(turbopack_root.resolve())
    return _build_environment(
        user_home=user_home,
        host_home=host_home,
        meiva_home=meiva_home,
        extra_path=extra_path,
        bin_dirs=tuple(
            path.parent for path in (node_bin, pnpm_path) if path is not None and path.is_absolute()
        ),
        facts=facts,
    )


def ensure_shared_node_modules(
    host_home: Path,
    release_dir: Path,
    *,
    pnpm_bin: Path | str,
    run: SubprocessRunner,
    node_bin: Path | None = None,
    pnpm_store_path: Path | None = None,
    extra_path: str | None = None,
    user_home: Path,
    meiva_home: Path | None = None,
    gateway_port: int = 8280,
) -> bool:
    web = release_dir / "ui" / "web"
    inputs = _node_inputs(web)
    sha = hashlib.sha256()
    for path in inputs:
        sha.update(path.relative_to(web).as_posix().encode() + b"\0" + path.read_bytes())
    key = sha.hexdigest()[:16]
    modules = _pool(host_home, "node_modules") / key
    # The pool entry wraps a real ``node_modules`` directory: node resolves bare
    # specifiers by walking up path components literally named ``node_modules``,
    # and the realpath of the link target must keep one.
    installed = modules / "node_modules"
    hit = installed.is_dir()
    if not hit:
        shutil.rmtree(modules, ignore_errors=True)
        # Not under the `node_modules` pool dir: corepack ignores package.json files
        # that live inside a path component named node_modules.
        staging = host_home / "shared" / f".tmp-node-{key}-{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        modules.parent.mkdir(parents=True, exist_ok=True)
        for path in inputs:
            target = staging / path.relative_to(web)
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(path, target)
        cmd = [str(pnpm_bin), "install", "--frozen-lockfile", "--prefer-offline"]
        if pnpm_store_path is not None:
            cmd.extend(["--store-dir", str(pnpm_store_path)])
        env = web_env(
            pnpm_bin=pnpm_bin,
            node_bin=node_bin,
            extra_path=extra_path,
            user_home=user_home,
            host_home=host_home,
            meiva_home=meiva_home,
            gateway_port=gateway_port,
        )
        rc, output = run(cmd, env, cwd=staging)
        if rc != 0:
            shutil.rmtree(staging, ignore_errors=True)
            raise RuntimeError(f"pnpm install failed (rc={rc}): {output.strip()[-400:]}")
        staging.replace(modules)
    _link(web / "node_modules", installed)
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
    pnpm_bin: Path | str,
    run: SubprocessRunner,
    force_rebuild: bool = False,
    node_bin: Path | None = None,
    pnpm_store_path: Path | None = None,  # noqa: ARG001 - accepted for call-site symmetry
    extra_path: str | None = None,
    user_home: Path,
    meiva_home: Path | None = None,
    gateway_port: int = 8280,
    single_origin: bool = False,
) -> bool:
    """Provide `<release>/ui/web/.next`, from the pool when the web inputs are unchanged."""
    web = release_dir / "ui" / "web"
    key = tree_digest(web)[:16] + ("-so" if single_origin else "")
    pooled = _pool(host_home, "web-builds") / key / ".next"
    hit = (pooled / "BUILD_ID").is_file() and not force_rebuild
    if hit:
        _clone_tree(pooled, web / ".next", run)
        _rewrite_server_paths(web / ".next", web)
    else:
        env = web_env(
            pnpm_bin=pnpm_bin,
            node_bin=node_bin,
            extra_path=extra_path,
            user_home=user_home,
            host_home=host_home,
            meiva_home=meiva_home,
            gateway_port=gateway_port,
            single_origin=single_origin,
            # The pooled node_modules symlink must stay within Turbopack's root.
            turbopack_root=host_home,
        )
        # The corepack pnpm shim reads packageManager from this cwd's package.json.
        rc, output = run([str(pnpm_bin), "build"], env, cwd=web)
        if rc != 0 or not (web / ".next" / "BUILD_ID").is_file():
            raise RuntimeError(f"web build failed (rc={rc}): {output.strip()[-400:]}")
        shutil.rmtree(web / ".next" / "cache", ignore_errors=True)
        shutil.rmtree(pooled.parent, ignore_errors=True)
        pooled.parent.mkdir(parents=True)
        _clone_tree(web / ".next", pooled, run)
    _ = (web / _WEB_MARKER).write_text(key, encoding="utf-8")
    return hit


def install_web_output(source: Path, release: Path) -> None:
    """Copy only the Next runtime assets and reuse the installed dependency pool."""
    web = source / "ui/web"
    target = release / "ui/web"
    target.mkdir(parents=True)
    for name in (".next", "public"):
        path = web / name
        if path.is_dir():
            _ = shutil.copytree(path, target / name, symlinks=True)
    for name in ("package.json", "next.config.ts", ".meiva-web-build"):
        _ = shutil.copy2(web / name, target / name)
    _rewrite_server_paths(target / ".next", target)
    (target / "node_modules").symlink_to((web / "node_modules").resolve(strict=True))


def prune_shared_pools(host_home: Path, protected_releases: Sequence[Path]) -> tuple[str, ...]:
    """Delete pool entries no protected release uses; returns the removed `kind/name` entries."""
    used: dict[str, set[str]] = {kind: set() for kind in _POOLS}
    for release in protected_releases:
        link = release / "ui/web/node_modules"
        if link.is_symlink():
            used["node_modules"].add(link.resolve().parent.name)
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
