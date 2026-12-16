from __future__ import annotations

import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from services.agent_runner.host_deploy.contracts import resolve_host_config_path

from .contracts import (
    AdoptionAction,
    AdoptionReport,
    HostLayout,
    format_release_id,
    validate_node_name,
)
from .fs_ops import atomic_symlink, copy_file_atomic, read_symlink_target, write_bytes_atomic
from .plist import (
    find_legacy_staging_paths,
    host_plist_label,
    render_host_plist,
    render_web_plist,
    web_plist_label,
)
from .web_deploy import validate_web_release

_REV_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")


@dataclass(frozen=True, slots=True)
class AdoptionSpec:
    host_home: Path
    node_name: str
    user_home: Path
    launch_agents_dir: Path
    python_bin: Path
    node_bin: Path | None = None
    meiva_home: Path | None = None
    host_port: int = 18281
    browser_port: int = 8280
    web_port: int = 8290
    bind_host: str = "127.0.0.1"
    legacy_host_home: Path | None = None
    legacy_web_dir: Path | None = None
    legacy_plists: tuple[Path, ...] = ()
    backup_dir: Path | None = None
    extra_host_args: Sequence[str] = ()
    host_env: Mapping[str, str] | None = None
    web_env: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class AdoptionPlan:
    report: AdoptionReport
    host_plist_bytes: bytes
    web_plist_bytes: bytes
    host_plist_path: Path
    web_plist_path: Path
    backup_dir: Path
    backup_files: tuple[tuple[Path, Path], ...]
    legacy_host_home: Path | None
    legacy_web_dir: Path | None
    adopted_host_release_id: str | None
    adopted_web_release_id: str | None


def _derive_web_release_id(legacy_web_dir: Path, build_id: str, *, now: datetime) -> str:
    rev_file = legacy_web_dir / "REVISION"
    if rev_file.is_file():
        rev = rev_file.read_text(encoding="utf-8").strip()
        if _REV_RE.fullmatch(rev) and ".." not in rev:
            return format_release_id("web-", sha=rev[:12], now=now)
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "-", build_id)[:24].strip("-")
    if sanitized and _REV_RE.fullmatch(sanitized) and ".." not in sanitized:
        return format_release_id("web-", sha=sanitized, now=now)
    return format_release_id("web-", now=now)


def _host_extra_args(browser_port: int, extra_args: Sequence[str]) -> tuple[str, ...]:
    if "--browser-port" in extra_args:
        return tuple(extra_args)
    return ("--browser-port", str(browser_port), *extra_args)


def _scan_plists_for_backups_and_warnings(
    plist_paths: Sequence[Path],
    backup_dir: Path,
) -> tuple[list[tuple[Path, Path]], list[str], list[AdoptionAction]]:
    backups: list[tuple[Path, Path]] = []
    warnings: list[str] = []
    actions: list[AdoptionAction] = []
    seen: set[Path] = set()
    for raw_path in plist_paths:
        path = raw_path.resolve()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        dst = backup_dir / "plists" / path.name
        backups.append((path, dst))
        actions.append(AdoptionAction(kind="backup", target=str(dst), detail=f"Backup {path}"))
        hits = find_legacy_staging_paths(path.read_bytes())
        if hits:
            msg = f"{path}: contains legacy staging path(s): {', '.join(sorted(set(hits)))}"
            warnings.append(msg)
            actions.append(AdoptionAction(kind="legacy_warning", target=str(path), detail=msg))
    return backups, warnings, actions


def _plan_legacy_host(
    legacy_host_home: Path,
    layout: HostLayout,
    backup_dir: Path,
) -> tuple[Path, str | None, list[tuple[Path, Path]], list[AdoptionAction]]:
    legacy = legacy_host_home.resolve()
    if not legacy.is_dir():
        raise FileNotFoundError(f"Legacy host home not found: {legacy}")
    backups: list[tuple[Path, Path]] = []
    actions: list[AdoptionAction] = []
    if (
        resolve_host_config_path(legacy).is_file()
        and layout.config_path.is_file()
        and legacy != layout.host_home
    ):
        dst = backup_dir / "host" / layout.config_path.name
        backups.append((layout.config_path, dst))
        actions.append(
            AdoptionAction(kind="backup", target=str(dst), detail=f"Backup {layout.config_path}")
        )
    current = read_symlink_target(legacy / "current")
    release_id = current.name if current is not None else None
    if release_id is None and (legacy / "releases").is_dir():
        candidates = sorted(
            p.name
            for p in (legacy / "releases").iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )
        release_id = candidates[-1] if candidates else None
    actions.append(
        AdoptionAction(
            kind="adopt_host_release",
            target=str(layout.host_home),
            detail=f"Adopt host home from {legacy}"
            + (f" (active={release_id})" if release_id else ""),
        )
    )
    return legacy, release_id, backups, actions


def plan_adoption(
    spec: AdoptionSpec,
    *,
    now: datetime,
    dry_run: bool = True,
) -> AdoptionPlan:
    node = validate_node_name(spec.node_name)
    layout = HostLayout(spec.host_home.resolve())
    agents_dir = spec.launch_agents_dir.resolve()
    host_label = host_plist_label(node)
    web_label = web_plist_label(node)
    host_plist_path = agents_dir / f"{host_label}.plist"
    web_plist_path = agents_dir / f"{web_label}.plist"

    stamp = now.astimezone(UTC).strftime("adopt-%Y%m%d-%H%M%SZ")
    backup_dir = (
        (layout.backups_dir / stamp) if spec.backup_dir is None else spec.backup_dir.resolve()
    )

    host_plist_bytes = render_host_plist(
        host_home=layout.host_home,
        config_path=layout.config_path,
        user_home=spec.user_home,
        entry_script=layout.node_entry_script,
        python_bin=spec.python_bin,
        label=host_label,
        meiva_home=spec.meiva_home,
        extra_env=spec.host_env,
        extra_args=_host_extra_args(spec.browser_port, spec.extra_host_args),
    )
    web_plist_bytes = render_web_plist(
        host_home=layout.host_home,
        user_home=spec.user_home,
        entry_script=layout.web_entry_script,
        python_bin=spec.python_bin,
        label=web_label,
        web_port=spec.web_port,
        gateway_port=spec.browser_port,
        bind_host=spec.bind_host,
        node_bin=spec.node_bin,
        extra_env=spec.web_env,
    )

    actions: list[AdoptionAction] = [
        AdoptionAction(
            kind="mkdir",
            target=str(layout.host_home),
            detail="Ensure bin/, releases/, web/releases/, state/, logs/",
        ),
        AdoptionAction(
            kind="install_entry",
            target=str(layout.node_entry_script),
            detail="Install canonical bin/node_entry.py",
        ),
        AdoptionAction(
            kind="install_entry",
            target=str(layout.web_entry_script),
            detail="Install canonical bin/web_entry.py",
        ),
    ]

    backups, warnings, plist_actions = _scan_plists_for_backups_and_warnings(
        [host_plist_path, web_plist_path, *spec.legacy_plists],
        backup_dir,
    )
    actions.extend(plist_actions)

    legacy_host: Path | None = None
    adopted_host_rel: str | None = None
    if spec.legacy_host_home is not None:
        legacy_host, adopted_host_rel, host_backups, host_actions = _plan_legacy_host(
            spec.legacy_host_home, layout, backup_dir
        )
        backups.extend(host_backups)
        actions.extend(host_actions)

    legacy_web: Path | None = None
    adopted_web_rel: str | None = None
    if spec.legacy_web_dir is not None:
        legacy_web = spec.legacy_web_dir.resolve()
        build_id = validate_web_release(legacy_web)
        adopted_web_rel = _derive_web_release_id(legacy_web, build_id, now=now)
        actions.append(
            AdoptionAction(
                kind="adopt_web_release",
                target=str(layout.web_releases_dir / adopted_web_rel),
                detail=f"Adopt web build from {legacy_web} (BUILD_ID={build_id})",
            )
        )

    actions.append(
        AdoptionAction(
            kind="write_plist",
            target=str(host_plist_path),
            detail=f"Write LaunchAgent {host_label}",
        )
    )
    actions.append(
        AdoptionAction(
            kind="write_plist",
            target=str(web_plist_path),
            detail=f"Write LaunchAgent {web_label}",
        )
    )

    report = AdoptionReport(
        host_home=str(layout.host_home),
        node_name=node,
        dry_run=dry_run,
        backup_dir=str(backup_dir),
        host_plist_path=str(host_plist_path),
        web_plist_path=str(web_plist_path),
        actions=tuple(actions),
        legacy_staging_warnings=tuple(warnings),
    )
    return AdoptionPlan(
        report=report,
        host_plist_bytes=host_plist_bytes,
        web_plist_bytes=web_plist_bytes,
        host_plist_path=host_plist_path,
        web_plist_path=web_plist_path,
        backup_dir=backup_dir,
        backup_files=tuple(backups),
        legacy_host_home=legacy_host,
        legacy_web_dir=legacy_web,
        adopted_host_release_id=adopted_host_rel,
        adopted_web_release_id=adopted_web_rel,
    )


def _adopt_legacy_host_files(
    legacy_host: Path,
    layout: HostLayout,
    adopted_release_id: str | None,
) -> None:
    if legacy_host == layout.host_home:
        return
    legacy_config = resolve_host_config_path(legacy_host)
    if legacy_config.is_file():
        copy_file_atomic(legacy_config, layout.config_path)
    legacy_releases = legacy_host / "releases"
    if legacy_releases.is_dir():
        for item in sorted(legacy_releases.iterdir()):
            if item.name.startswith(".") or not item.is_dir():
                continue
            dst = layout.releases_dir / item.name
            if not dst.exists():
                _ = shutil.copytree(item, dst, symlinks=True)
    if adopted_release_id is not None:
        target = layout.releases_dir / adopted_release_id
        if target.exists():
            prior = read_symlink_target(layout.current_link)
            if prior is not None and prior != target:
                atomic_symlink(layout.previous_link, prior)
            atomic_symlink(layout.current_link, target)


def _adopt_legacy_web_files(
    legacy_web: Path,
    layout: HostLayout,
    adopted_web_release_id: str,
) -> None:
    target = layout.web_releases_dir / adopted_web_release_id
    if not target.exists():
        _ = shutil.copytree(
            legacy_web,
            target,
            ignore=shutil.ignore_patterns(".git", ".turbo", ".DS_Store"),
            symlinks=True,
        )
    _ = validate_web_release(target)
    prior = read_symlink_target(layout.web_current_link)
    if prior is not None and prior != target:
        atomic_symlink(layout.web_previous_link, prior)
    atomic_symlink(layout.web_current_link, target)


def apply_adoption(
    spec: AdoptionSpec,
    *,
    now: datetime,
    dry_run: bool = True,
) -> AdoptionReport:
    plan = plan_adoption(spec, now=now, dry_run=dry_run)
    if dry_run:
        return plan.report

    if plan.backup_files:
        plan.backup_dir.mkdir(parents=True, exist_ok=True)
        for src, dst in plan.backup_files:
            dst.parent.mkdir(parents=True, exist_ok=True)
            copy_file_atomic(src, dst)

    layout = HostLayout(spec.host_home.resolve())
    for directory in (
        layout.bin_dir,
        layout.releases_dir,
        layout.web_releases_dir,
        layout.state_dir,
        layout.logs_dir,
        plan.host_plist_path.parent,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    pkg_dir = Path(__file__).resolve().parent
    copy_file_atomic(pkg_dir / "node_entry.py", layout.node_entry_script, mode=0o755)
    copy_file_atomic(pkg_dir / "web_entry.py", layout.web_entry_script, mode=0o755)

    if plan.legacy_host_home is not None:
        _adopt_legacy_host_files(plan.legacy_host_home, layout, plan.adopted_host_release_id)
    if plan.legacy_web_dir is not None and plan.adopted_web_release_id is not None:
        _adopt_legacy_web_files(plan.legacy_web_dir, layout, plan.adopted_web_release_id)

    write_bytes_atomic(plan.host_plist_path, plan.host_plist_bytes, mode=0o644)
    write_bytes_atomic(plan.web_plist_path, plan.web_plist_bytes, mode=0o644)
    return plan.report
