"""Discovery, isolated venv staging, and plist retargeting for `meiva.bridge.*` units."""

from __future__ import annotations

import plistlib
import shutil
from dataclasses import dataclass
from pathlib import Path
from stat import S_IMODE
from typing import Final, NamedTuple
from xml.parsers.expat import ExpatError

from pydantic import TypeAdapter

from base.host.env.processes import ProcessHomes
from base.host.system.launchd import launcher_prefix_length
from base.native_process.loaded_commit import read_release_record
from meiva_meta_harness.host_deploy import (
    SubprocessRunner,
    install_unit_venv,
    module_in_release,
    release_distribution,
    select_releases_to_prune,
    validate_release_id,
)

from .config import RootConfig

BRIDGE_PLIST_PREFIX: Final[str] = "meiva.bridge."
_PLIST_DICT = TypeAdapter(dict[str, object])
_STR_LIST = TypeAdapter(list[str])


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


def _bridge_definition(plist_path: Path) -> dict[str, object]:
    raw = plist_path.read_bytes()
    try:
        return _PLIST_DICT.validate_python(plistlib.loads(raw))
    except (ExpatError, LookupError, ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"Bridge plist is not a dictionary: {plist_path}") from exc


def _bridge_arguments(loaded: dict[str, object], plist_path: Path) -> list[str]:
    try:
        args = _STR_LIST.validate_python(loaded.get("ProgramArguments"), strict=True)
    except ValueError as exc:
        raise ValueError(
            f"Bridge plist ProgramArguments must be a non-empty string list: {plist_path}"
        ) from exc
    if len(args) <= launcher_prefix_length(args):
        raise ValueError(f"Bridge plist ProgramArguments must contain an executable: {plist_path}")
    return args


def _parse_bridge_plist(plist_path: Path) -> BridgeUnit:
    loaded = _bridge_definition(plist_path)
    label = loaded.get("Label")
    if not isinstance(label, str) or not label or label != plist_path.stem:
        raise ValueError(f"Bridge plist Label {label!r} does not match {plist_path.stem!r}")
    args = _bridge_arguments(loaded, plist_path)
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
    """What keeps the installed Bridges from being known, one line each: a plist that says nothing
    usable, or a directory that cannot be listed."""


def discover_bridges(agents_dir: Path) -> DiscoveredBridges:
    """The installed `meiva.bridge.*.plist` LaunchAgents in `agents_dir`."""
    units: list[BridgeUnit] = []
    unreadable: list[str] = []
    try:
        # `Path.glob` takes a directory that it may not list for an empty one.
        paths = sorted(agents_dir.iterdir())
    except FileNotFoundError:
        paths = []
    except OSError as error:
        return DiscoveredBridges(unreadable=(f"bridges: {error}",))
    for path in paths:
        if not (path.name.startswith(BRIDGE_PLIST_PREFIX) and path.name.endswith(".plist")):
            continue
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
            unit=release_distribution(source),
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
    """Return the plist with its interpreter, and the module it runs, those of `python_bin`."""
    loaded = _bridge_definition(unit.plist_path)
    args = _bridge_arguments(loaded, unit.plist_path)
    interpreter = launcher_prefix_length(args)
    args[interpreter] = str(python_bin)
    if "-m" in args[interpreter:-1]:
        module = args.index("-m", interpreter) + 1
        # `<bridge release>/.venv/bin/python`
        args[module] = module_in_release(args[module], python_bin.parents[2])
    loaded["ProgramArguments"] = args
    return plistlib.dumps(loaded, fmt=plistlib.FMT_XML, sort_keys=False)


def referenced_bridge_releases(meiva_home: Path, agents_dir: Path) -> set[str]:
    """Return release names referenced by installed `meiva.bridge.*` plists.

    Raises when one of them says nothing usable: the release that Bridge runs from is unknown then,
    and a prune would take it for unused.
    """
    releases = bridge_releases_dir(meiva_home).resolve()
    names: set[str] = set()
    found = discover_bridges(agents_dir)
    if found.unreadable:
        raise ValueError(
            f"which releases the Bridges run is unknown: {'; '.join(found.unreadable)}"
        )
    for unit in found.units:
        args = unit.program_arguments
        exe = Path(args[launcher_prefix_length(args)])
        try:
            # A virtualenv interpreter often symlinks to the shared toolchain.
            # The directory through which the bridge runs is the release we retain.
            rel = (exe.parent.resolve() / exe.name).relative_to(releases)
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
