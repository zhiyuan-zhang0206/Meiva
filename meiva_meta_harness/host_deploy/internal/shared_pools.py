"""Immutable per-host dependency and web-build pools shared by every release tree.

Pools live under `<host_home>/shared/` and are keyed by the hash of their inputs, so releases
that do not change a lockfile or `ui/web` reuse the previous result instead of rebuilding.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import GATEWAY_URL_ENV
from base.host.env.harness_binaries import harness_unit_path
from base.host.env.process_lifecycle import DeployOperation, ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.host.system import local_signing
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from base.paths import permissions_helper_app_path

from ..config import LocalDeployConfig
from ..contracts import SubprocessRunner
from ..release_package import release_package
from .deploy_inputs import tree_digest

_WEB_MARKER: Final[str] = ".meiva-web-build"
RUST_BUILD_MARKER: Final[str] = ".meiva-rust-build"
RUST_BIN_DIR: Final[str] = "rust-bin"
# launchd starts the updater without Homebrew's directory on PATH.
CARGO_SYSTEM_DIRS: Final[tuple[Path, ...]] = (Path("/opt/homebrew/bin"),)
_POOLS: Final[tuple[str, ...]] = ("node_modules", "web-builds", "rust-builds")
_STAGING_PREFIX: Final[str] = ".tmp-"


@dataclass(frozen=True, slots=True)
class RustCrateSpec:
    """Known workspace-independent Rust runtime crate, binary name, and codesign identifier."""

    # Below the release's top-level package in `RUST_CRATES`, below the source root once discovered.
    rel_dir: str
    binary_name: str
    codesign_identifier: str


@dataclass(frozen=True, slots=True)
class RustBuildResult:
    """Outcome of ensuring `<host_home>/shared/rust-builds/<hash>` for a source tree."""

    key: str | None
    hit: bool
    built: bool
    pool_dir: Path | None
    binaries: tuple[str, ...]


RUST_CRATES: Final[tuple[RustCrateSpec, ...]] = (
    RustCrateSpec(
        "desktop/rust_bridge",
        "meiva-mcp-bridge",
        "com.meiva.mcp-bridge",
    ),
    RustCrateSpec(
        "cli/rust_client",
        "meiva",
        "com.meiva.cli",
    ),
    RustCrateSpec(
        "host_root/rust_supervisor",
        "meiva-host-root",
        "com.meiva.host-root",
    ),
)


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


@contextmanager
def _pool_staging(host_home: Path, name: str) -> Generator[Path]:
    """An empty directory to fill and then rename into a pool: an entry there is always whole.

    It is not under the `node_modules` pool dir: corepack ignores package.json files that live
    inside a path component named node_modules.
    """
    staging = host_home / "shared" / f"{_STAGING_PREFIX}{name}-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        yield staging
    finally:
        shutil.rmtree(staging, ignore_errors=True)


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
    unit: str,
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
    turbopack_root: Path | None = None,
) -> dict[str, str]:
    """Build the pnpm child environment including the web build launch facts."""
    pnpm_path = Path(pnpm_bin)
    facts = {
        "NODE_ENV": "production",
        "NEXT_TELEMETRY_DISABLED": "1",
        GATEWAY_URL_ENV: f"http://127.0.0.1:{gateway_port}",
    }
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
        with _pool_staging(host_home, f"node-{key}") as staging:
            for path in inputs:
                target = staging / path.relative_to(web)
                target.parent.mkdir(parents=True, exist_ok=True)
                _ = shutil.copy2(path, target)
            rc, output = run(cmd, env, cwd=staging)
            if rc != 0:
                raise RuntimeError(f"pnpm install failed (rc={rc}): {output.strip()[-400:]}")
            _ = staging.replace(modules)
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
) -> bool:
    """Provide `<release>/ui/web/.next`, from the pool when the web inputs are unchanged."""
    web = release_dir / "ui" / "web"
    # `next build` writes the gateway's address into the build, so a build is only for that port.
    key = hashlib.sha256(f"{tree_digest(web)} {gateway_port}".encode()).hexdigest()[:16]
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
            # The pooled node_modules symlink must stay within Turbopack's root.
            turbopack_root=host_home,
        )
        # The corepack pnpm shim reads packageManager from this cwd's package.json.
        rc, output = run([str(pnpm_bin), "build"], env, cwd=web)
        if rc != 0 or not (web / ".next" / "BUILD_ID").is_file():
            raise RuntimeError(f"web build failed (rc={rc}): {output.strip()[-400:]}")
        shutil.rmtree(web / ".next" / "cache", ignore_errors=True)
        with _pool_staging(host_home, f"web-{key}") as staging:
            _clone_tree(web / ".next", staging / ".next", run)
            shutil.rmtree(pooled.parent, ignore_errors=True)
            _ = staging.replace(pooled.parent)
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


def discover_rust_crates(source_root: Path) -> tuple[RustCrateSpec, ...]:
    """Return known Rust crates present in `source_root` (each holding a `Cargo.toml`)."""
    package = release_package(source_root)
    crates = (replace(spec, rel_dir=f"{package}/{spec.rel_dir}") for spec in RUST_CRATES)
    return tuple(spec for spec in crates if (source_root / spec.rel_dir / "Cargo.toml").is_file())


def _cargo_directories(
    *, user_home: Path, path_env: str, system_dirs: Sequence[Path]
) -> tuple[Path, ...]:
    on_path = (Path(entry) for entry in path_env.split(os.pathsep) if entry)
    return tuple(dict.fromkeys((*on_path, user_home / ".cargo" / "bin", *system_dirs)))


def locate_cargo_binary(
    *, user_home: Path, path_env: str, system_dirs: Sequence[Path] = CARGO_SYSTEM_DIRS
) -> Path | None:
    """Locate `cargo` across `path_env`, `<user_home>/.cargo/bin`, and `system_dirs`."""
    for directory in _cargo_directories(
        user_home=user_home, path_env=path_env, system_dirs=system_dirs
    ):
        candidate = directory / "cargo"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _rust_crate_inputs(crate_dir: Path) -> list[Path]:
    found = [crate_dir / name for name in ("Cargo.toml", "Cargo.lock", "build.rs")]
    inputs = [path for path in found if path.is_file()]
    src_dir = crate_dir / "src"
    if src_dir.is_dir():
        inputs.extend(sorted(path for path in src_dir.rglob("*.rs") if path.is_file()))
    return inputs


def _rust_signing_policy(*, platform: str, helper_dir: Path) -> tuple[str, Path | None]:
    if platform != "darwin":
        return ("none", None)
    if local_signing.keychain_path(helper_dir).is_file():
        return (f"darwin:cert:{local_signing.policy()}", helper_dir)
    return ("darwin:adhoc:v1", None)


def rust_build_digest(
    source_root: Path,
    crates: Sequence[RustCrateSpec],
    *,
    rustc_version: str,
    signing_policy: str,
) -> str:
    """Deterministic SHA-256 over crate inputs, rustc version, and signing policy."""
    sha = hashlib.sha256()
    sha.update(f"R {rustc_version.strip()}\n".encode())
    sha.update(f"S {signing_policy}\n".encode())
    for spec in crates:
        crate_dir = source_root / spec.rel_dir
        sha.update(f"C {spec.rel_dir} {spec.binary_name} {spec.codesign_identifier}\n".encode())
        for path in _rust_crate_inputs(crate_dir):
            rel = path.relative_to(crate_dir).as_posix()
            sha.update(f"F {rel}\0".encode() + path.read_bytes() + b"\0")
    return sha.hexdigest()


def _link_rust_binaries(
    source_root: Path, pooled_bin: Path, crates: Sequence[RustCrateSpec]
) -> None:
    out_dir = source_root / RUST_BIN_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    for spec in crates:
        _link(out_dir / spec.binary_name, pooled_bin / spec.binary_name)


def _sign_staged_rust_binaries(
    staged_binaries: Sequence[tuple[RustCrateSpec, Path]],
    *,
    source_root: Path,
    env: dict[str, str],
    signing_app_dir: Path | None,
    run: SubprocessRunner,
) -> None:
    if signing_app_dir is not None:

        def _signing_runner(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
            rc, output = run(cmd, env, cwd=source_root, operation=DeployOperation.PREFLIGHT)
            if rc != 0:
                label = " ".join(cmd[:2])
                raise local_signing.SigningIdentityError(
                    f"{label} failed (rc={rc}): {output.strip()[-400:]}"
                )
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=rc,
                stdout=output.encode("utf-8"),
                stderr=b"",
            )

        local_signing.require(_signing_runner, app_dir=signing_app_dir)
    for spec, dest in staged_binaries:
        cmd = local_signing.sign_binary_arguments(
            dest,
            identifier=spec.codesign_identifier,
            app_dir=signing_app_dir,
        )
        rc, output = run(cmd, env, cwd=source_root, operation=DeployOperation.PREFLIGHT)
        if rc != 0:
            raise RuntimeError(
                f"codesign failed for {spec.binary_name} (rc={rc}): {output.strip()[-400:]}"
            )


def _build_rust_crates(
    *,
    source_root: Path,
    crates: Sequence[RustCrateSpec],
    cargo_bin: Path,
    env: dict[str, str],
    staging: Path,
    pooled: Path,
    platform: str,
    signing_app_dir: Path | None,
    run: SubprocessRunner,
) -> None:
    staged_bin = staging / "bin"
    staged_bin.mkdir(parents=True)
    staged_binaries: list[tuple[RustCrateSpec, Path]] = []
    for spec in crates:
        crate_dir = source_root / spec.rel_dir
        target_dir = staging / f"target-{spec.binary_name}"
        cmd = [
            str(cargo_bin),
            "build",
            "--release",
            "--manifest-path",
            str(crate_dir / "Cargo.toml"),
            "--target-dir",
            str(target_dir),
            "--config",
            'profile.release.strip="symbols"',
        ]
        if (crate_dir / "Cargo.lock").is_file():
            cmd.append("--locked")
        rc, output = run(cmd, env, cwd=crate_dir, operation=DeployOperation.UV_PNPM)
        built = target_dir / "release" / spec.binary_name
        if rc != 0 or not built.is_file():
            raise RuntimeError(
                f"cargo build failed for {spec.binary_name} (rc={rc}): {output.strip()[-400:]}"
            )
        dest = staged_bin / spec.binary_name
        _ = shutil.copy2(built, dest)
        dest.chmod(0o755)
        staged_binaries.append((spec, dest))
        shutil.rmtree(target_dir, ignore_errors=True)
    if platform == "darwin":
        _sign_staged_rust_binaries(
            staged_binaries,
            source_root=source_root,
            env=env,
            signing_app_dir=signing_app_dir,
            run=run,
        )
    shutil.rmtree(pooled, ignore_errors=True)
    pooled.parent.mkdir(parents=True, exist_ok=True)
    _ = staging.replace(pooled)


def _prepare_rust_toolchain(
    *,
    host_home: Path,
    source_root: Path,
    user_home: Path,
    extra_path: str | None,
    path_env: str | None,
    meiva_home: Path | None,
    cargo_system_dirs: Sequence[Path],
    run: SubprocessRunner,
) -> tuple[Path, dict[str, str], str]:
    raw_path = path_env if path_env is not None else os.environ.get("PATH", "")
    search_path = os.pathsep.join(entry for entry in (raw_path, extra_path) if entry)
    cargo_bin = locate_cargo_binary(
        user_home=user_home, path_env=search_path, system_dirs=cargo_system_dirs
    )
    if cargo_bin is None:
        searched = _cargo_directories(
            user_home=user_home, path_env=search_path, system_dirs=cargo_system_dirs
        )
        raise FileNotFoundError(
            "cargo is required to build staged Rust crates; searched: "
            + ", ".join(map(str, searched))
        )
    env = _build_environment(
        user_home=user_home,
        host_home=host_home,
        meiva_home=meiva_home,
        extra_path=search_path or None,
        bin_dirs=(cargo_bin.parent, user_home / ".cargo" / "bin"),
        facts={},
    )
    rustc_candidate = cargo_bin.parent / "rustc"
    rustc_bin = str(rustc_candidate) if rustc_candidate.is_file() else "rustc"
    rc, rustc_out = run([rustc_bin, "-vV"], env, cwd=source_root, operation=DeployOperation.UV_PNPM)
    if rc != 0:
        raise RuntimeError(f"rustc -vV failed (exit={rc}): {rustc_out.strip()[-400:]}")
    return cargo_bin, env, rustc_out


def ensure_rust_builds(
    host_home: Path,
    source_root: Path,
    *,
    user_home: Path,
    run: SubprocessRunner,
    extra_path: str | None = None,
    path_env: str | None = None,
    meiva_home: Path | None = None,
    platform: str | None = None,
    cargo_system_dirs: Sequence[Path] = CARGO_SYSTEM_DIRS,
) -> RustBuildResult:
    """Ensure content-hashed stripped release binaries for any Rust crates in `source_root`."""
    crates = discover_rust_crates(source_root)
    if not crates:
        return RustBuildResult(key=None, hit=False, built=False, pool_dir=None, binaries=())
    cargo_bin, env, rustc_out = _prepare_rust_toolchain(
        host_home=host_home,
        source_root=source_root,
        user_home=user_home,
        extra_path=extra_path,
        path_env=path_env,
        meiva_home=meiva_home,
        cargo_system_dirs=cargo_system_dirs,
        run=run,
    )
    helper_dir = permissions_helper_app_path(
        meiva_home if meiva_home is not None else user_home / ".meiva"
    )
    target_platform = sys.platform if platform is None else platform
    signing_policy, signing_app_dir = _rust_signing_policy(
        platform=target_platform,
        helper_dir=helper_dir,
    )
    key = rust_build_digest(
        source_root,
        crates,
        rustc_version=rustc_out,
        signing_policy=signing_policy,
    )[:16]
    pooled = _pool(host_home, "rust-builds") / key
    pooled_bin = pooled / "bin"
    binaries = tuple(spec.binary_name for spec in crates)
    hit = all(
        (pooled_bin / name).is_file() and os.access(pooled_bin / name, os.X_OK) for name in binaries
    )
    if not hit:
        staging = host_home / "shared" / f"{_STAGING_PREFIX}rust-{key}-{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        try:
            _build_rust_crates(
                source_root=source_root,
                crates=crates,
                cargo_bin=cargo_bin,
                env=env,
                staging=staging,
                pooled=pooled,
                platform=target_platform,
                signing_app_dir=signing_app_dir,
                run=run,
            )
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    _link_rust_binaries(source_root, pooled_bin, crates)
    _ = (source_root / RUST_BUILD_MARKER).write_text(key, encoding="utf-8")
    return RustBuildResult(
        key=key,
        hit=hit,
        built=not hit,
        pool_dir=pooled,
        binaries=binaries,
    )


def install_rust_output(source: Path, release: Path) -> None:
    """Link pooled Rust binaries and copy the pool marker into a staged release."""
    marker = source / RUST_BUILD_MARKER
    if not marker.is_file():
        return
    _ = shutil.copy2(marker, release / RUST_BUILD_MARKER)
    src_bin = source / RUST_BIN_DIR
    if not src_bin.is_dir():
        return
    for entry in sorted(src_bin.iterdir()):
        if entry.is_file() or entry.is_symlink():
            _link(release / RUST_BIN_DIR / entry.name, entry.resolve(strict=True))


def _remove_entry(entry: Path) -> bool:
    """Delete a pool entry, or a file that does not belong there; whether it is gone."""
    if entry.is_dir() and not entry.is_symlink():
        shutil.rmtree(entry, ignore_errors=True)
        return not entry.exists()
    entry.unlink(missing_ok=True)
    return True


def remove_abandoned_staging(host_home: Path) -> tuple[str, ...]:
    """Delete what killed builds left beside the pools; returns the names that are gone.

    No build may run meanwhile: `meiva-root` stages one release at a time, and calls this before
    its builds and after them.
    """
    abandoned = sorted((host_home / "shared").glob(f"{_STAGING_PREFIX}*"))
    return tuple(entry.name for entry in abandoned if _remove_entry(entry))


def prune_shared_pools(host_home: Path, protected_releases: Sequence[Path]) -> tuple[str, ...]:
    """Delete pool entries no protected release uses, and what killed builds left; returns the
    entries that are gone, `kind/name` for those of a pool."""
    used: dict[str, set[str]] = {kind: set() for kind in _POOLS}
    for release in protected_releases:
        link = release / "ui/web/node_modules"
        if link.is_symlink():
            used["node_modules"].add(link.resolve().parent.name)
        marker = release / "ui" / "web" / _WEB_MARKER
        if marker.is_file():
            used["web-builds"].add(marker.read_text(encoding="utf-8").strip())
        rust_marker = release / RUST_BUILD_MARKER
        if rust_marker.is_file():
            used["rust-builds"].add(rust_marker.read_text(encoding="utf-8").strip())
    removed = list(remove_abandoned_staging(host_home))
    for kind in _POOLS:
        root = host_home / "shared" / kind
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if entry.name not in used[kind] and _remove_entry(entry):
                removed.append(f"{kind}/{entry.name}")
    return tuple(removed)
