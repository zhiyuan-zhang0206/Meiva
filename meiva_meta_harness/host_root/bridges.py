"""Discovery, isolated venv staging, and plist retargeting for `meiva.bridge.*` units."""

from __future__ import annotations

import logging
import plistlib
import shutil
from dataclasses import dataclass
from pathlib import Path
from stat import S_IMODE
from typing import Final, NamedTuple
from xml.parsers.expat import ExpatError

from pydantic import TypeAdapter

from base.host.env.processes import ProcessHomes
from base.native_process.loaded_commit import read_release_record
from meiva_meta_harness.host_deploy import (
    SubprocessRunner,
    install_unit_venv,
    select_releases_to_prune,
    validate_release_id,
)

from .config import RootConfig

BRIDGE_PLIST_PREFIX: Final[str] = "meiva.bridge."
_PLIST_DICT = TypeAdapter(dict[str, object])
_STR_LIST = TypeAdapter(list[str])
_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BridgeUnit:
    """One discovered external bridge LaunchAgent definition."""

    label: str
    plist_path: Path
    program_arguments: tuple[str, ...]
    mode: int


def bridge_releases_dir(meiva_home: Path) -> Path:
    """Directory holding isolated bridge release virtualenvs (`<meiva_home>/bridge/releases`)."""
    return meiva_home / "bridge" / "releases"


def bridge_release_python(meiva_home: Path, release_id: str) -> Path:
    """Python interpreter path for one staged bridge release."""
    return (
        bridge_releases_dir(meiva_home)
        / validate_release_id(release_id)
        / ".venv"
        / "bin"
        / "python"
    )


def _parse_bridge_plist(plist_path: Path) -> BridgeUnit:
    raw = plist_path.read_bytes()
    try:
        loaded = _PLIST_DICT.validate_python(plistlib.loads(raw))
    except (ExpatError, ValueError) as exc:
        raise ValueError(f"Bridge plist is not a dictionary: {plist_path}") from exc
    label = loaded.get("Label")
    if not isinstance(label, str) or not label or label != plist_path.stem:
        raise ValueError(f"Bridge plist Label {label!r} does not match {plist_path.stem!r}")
    try:
        args = _STR_LIST.validate_python(loaded.get("ProgramArguments"))
    except ValueError as exc:
        raise ValueError(
            f"Bridge plist ProgramArguments must be a non-empty string list: {plist_path}"
        ) from exc
    if not args:
        raise ValueError(
            f"Bridge plist ProgramArguments must be a non-empty string list: {plist_path}"
        )
    mode = S_IMODE(plist_path.stat().st_mode)
    return BridgeUnit(
        label=label,
        plist_path=plist_path,
        program_arguments=tuple(args),
        mode=mode,
    )


class DiscoveredBridges(NamedTuple):
    units: tuple[BridgeUnit, ...] = ()
    unreadable: tuple[str, ...] = ()
    """The installed Bridges whose plist says nothing usable, one line each."""


def discover_bridges(agents_dir: Path) -> DiscoveredBridges:
    """The installed `meiva.bridge.*.plist` LaunchAgents in `agents_dir`."""
    units: list[BridgeUnit] = []
    unreadable: list[str] = []
    for path in sorted(agents_dir.glob(f"{BRIDGE_PLIST_PREFIX}*.plist")):
        try:
            units.append(_parse_bridge_plist(path))
        except (OSError, ValueError) as error:
            unreadable.append(f"{path.stem}: {error}")
    return DiscoveredBridges(tuple(units), tuple(unreadable))


def stage_bridge_venv(
    *,
    source: Path,
    release_id: str,
    sha: str,
    config: RootConfig,
    run: SubprocessRunner,
) -> Path:
    """Build `<meiva_home>/bridge/releases/<release_id>/.venv` cleanly (idempotent per sha)."""
    validated_id = validate_release_id(release_id)
    release_dir = bridge_releases_dir(config.meiva_home) / validated_id
    python_bin = release_dir / ".venv" / "bin" / "python"
    if python_bin.is_file():
        record = read_release_record(release_dir)
        if record is not None and record.commit == sha:
            return python_bin
        shutil.rmtree(release_dir, ignore_errors=True)
    release_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        homes = ProcessHomes(config.user_home, config.host_home, config.meiva_home)
        _ = install_unit_venv(
            source=source,
            release_dir=release_dir,
            unit="meiva-meta-harness",
            config=config.deploy,
            homes=homes,
            run=run,
            expected_sha=sha,
        )
    except Exception:
        shutil.rmtree(release_dir, ignore_errors=True)
        raise
    return python_bin


def retarget_bridge_plist(unit: BridgeUnit, *, python_bin: Path) -> bytes:
    """Return `unit`'s plist bytes with `ProgramArguments[0]` pointed at `python_bin`."""
    try:
        loaded = _PLIST_DICT.validate_python(plistlib.loads(unit.plist_path.read_bytes()))
    except (ExpatError, ValueError) as exc:
        raise ValueError(f"Bridge plist is not a dictionary: {unit.plist_path}") from exc
    try:
        args = _STR_LIST.validate_python(loaded.get("ProgramArguments"))
    except ValueError as exc:
        raise ValueError(
            f"Bridge plist ProgramArguments must be a non-empty string list: {unit.plist_path}"
        ) from exc
    if not args:
        raise ValueError(
            f"Bridge plist ProgramArguments must be a non-empty string list: {unit.plist_path}"
        )
    updated = dict(loaded)
    updated["ProgramArguments"] = [str(python_bin), *args[1:]]
    return plistlib.dumps(updated, fmt=plistlib.FMT_XML, sort_keys=False)


def referenced_bridge_releases(meiva_home: Path, agents_dir: Path) -> set[str]:
    """Return release names referenced by installed `meiva.bridge.*` plists."""
    releases = bridge_releases_dir(meiva_home).resolve()
    names: set[str] = set()
    found = discover_bridges(agents_dir)
    for line in found.unreadable:
        _log.warning("Unreadable bridge plist during prune check: %s", line)
    for unit in found.units:
        if not unit.program_arguments:
            continue
        exe = Path(unit.program_arguments[0])
        try:
            rel = exe.resolve(strict=False).relative_to(releases)
        except ValueError:
            continue
        if rel.parts:
            names.add(rel.parts[0])
    return names


def prune_bridge_releases(
    meiva_home: Path,
    *,
    protected_names: set[str],
    keep: int,
) -> tuple[str, ...]:
    """Prune superseded bridge release venvs while preserving `protected_names`."""
    releases = bridge_releases_dir(meiva_home)
    if not releases.is_dir():
        return ()
    entries = [
        (child.name, child.lstat().st_mtime_ns)
        for child in sorted(releases.iterdir())
        if not child.name.startswith(".") and (child.is_dir() or child.is_symlink())
    ]
    _kept, removed = select_releases_to_prune(entries, protected_names=protected_names, keep=keep)
    for name in removed:
        candidate = releases / name
        if candidate.is_symlink():
            candidate.unlink()
        else:
            shutil.rmtree(candidate)
    return removed


__all__ = [
    "BRIDGE_PLIST_PREFIX",
    "BridgeUnit",
    "DiscoveredBridges",
    "bridge_release_python",
    "bridge_releases_dir",
    "discover_bridges",
    "prune_bridge_releases",
    "referenced_bridge_releases",
    "retarget_bridge_plist",
    "stage_bridge_venv",
]
