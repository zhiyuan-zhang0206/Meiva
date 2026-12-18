# INVARIANT: launchd starts this file with the bare toolchain Python (no venv, no PYTHONPATH), so it
# must stay 100% stdlib: never import a third-party package or any module from this repository.
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TypeGuard


def resolve_host_config_path(home: Path) -> Path:
    host_json = home / "host.json"
    return host_json if host_json.exists() else (home / "node.json")


HOST_RUNTIME_MODULE = "services.agent_runner.agent_host.invocation.host_runtime"


def resolve_entry_target(
    home: Path,
    *,
    config: Path | None = None,
    extra_args: Sequence[str] = (),
    module: str = HOST_RUNTIME_MODULE,
) -> tuple[Path, list[str], Path]:
    resolved_home = home.resolve()
    current_dir = resolved_home / "current"
    if not current_dir.exists():
        raise FileNotFoundError(f"Current release link does not exist: {current_dir}")
    release_root = current_dir.resolve()
    source_link = release_root / "source"
    source_root = source_link.resolve() if source_link.exists() else release_root
    if (
        not (source_root / Path(*module.split("."))).with_suffix(".py").is_file()
        and not (source_root / Path(*module.split("."))).is_dir()
    ):
        raise FileNotFoundError(f"Release source directory is invalid: {source_root}")
    venv_python = release_root / ".venv" / "bin" / "python"
    if not venv_python.exists():
        venv_python = source_root / ".venv" / "bin" / "python"
    if not venv_python.exists():
        raise FileNotFoundError(f"Release virtualenv python not found under {release_root}")
    if module == HOST_RUNTIME_MODULE:
        config_path = (
            resolve_host_config_path(resolved_home) if config is None else config.resolve()
        )
        cmd = [
            str(venv_python),
            "-m",
            module,
            "--home",
            str(resolved_home),
            "--config",
            str(config_path),
            *extra_args,
        ]
    else:
        cmd = [str(venv_python), "-m", module, *extra_args]
    return venv_python, cmd, source_root


def build_entry_env(
    base_env: Mapping[str, str], *, source_root: Path, home: Path
) -> dict[str, str]:
    env = dict(base_env)
    prior_pp = env.get("PYTHONPATH", "")
    parts = [str(source_root)]
    if prior_pp:
        parts.append(prior_pp)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    _ = env.setdefault("MEIVA_HOME", str(home.resolve()))
    return env


# The release-owned unit table (`scripts/host_ops/host_deploy/units`) renders `units.json` into
# `<release>/.meiva-units`. A spec names the release as `{release}` and that directory as `{units}`.
UNITS_FILE = Path(".meiva-units") / "units.json"
UNITS_FORMAT = 1
_RELEASE = "{release}"
_UNITS = "{units}"


def _is_str_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)  # pyright: ignore[reportUnknownVariableType]


def _is_str_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)  # pyright: ignore[reportUnknownVariableType]


def _record(document: object, unit: str, instance: str | None) -> dict[str, object]:
    if not _is_str_dict(document) or document.get("format") != UNITS_FORMAT:
        raise ValueError(f"units.json is not format {UNITS_FORMAT}")
    entries = document.get("units")
    candidates: list[object] = list(entries) if isinstance(entries, list) else []  # pyright: ignore[reportUnknownArgumentType]
    found = [
        entry
        for entry in candidates
        if _is_str_dict(entry) and entry.get("unit") == unit and entry.get("instance") == instance
    ]
    if len(found) != 1:
        raise LookupError(f"units.json defines no single unit {unit!r} instance {instance!r}")
    return found[0]


def resolve_unit(
    home: Path, unit: str, instance: str | None
) -> tuple[list[str], dict[str, str], Path]:
    """The argv, environment overlay and working directory of `unit` in the current release.

    `current` is resolved once, so the whole spec comes from one release. Raises
    FileNotFoundError when the release or its units are missing, LookupError for a unit the
    release does not define and ValueError for a malformed spec.
    """
    release = (home.resolve() / "current").resolve(strict=True)
    units_dir = (release / UNITS_FILE.parent).resolve(strict=True)
    loaded: object = json.loads((units_dir / UNITS_FILE.name).read_text("utf-8"))  # pyright: ignore[reportAny]
    record = _record(loaded, unit, instance)

    def place(text: str) -> str:
        return text.replace(_RELEASE, str(release)).replace(_UNITS, str(units_dir))

    raw_argv, raw_env, cwd = record.get("argv"), record.get("env"), record.get("cwd")
    if not _is_str_list(raw_argv) or not raw_argv or not isinstance(cwd, str):
        raise ValueError(f"unit {unit!r} needs an argv list and a working directory")
    if not _is_str_dict(raw_env) or not all(isinstance(v, str) for v in raw_env.values()):
        raise ValueError(f"unit {unit!r} env must map names to strings")
    argv = [place(arg) for arg in raw_argv]
    if not Path(argv[0]).is_absolute():
        raise ValueError(f"unit {unit!r} program is not an absolute path: {argv[0]}")
    return argv, {key: place(str(value)) for key, value in raw_env.items()}, Path(place(cwd))


class _UnitArgs(argparse.Namespace):
    unit: str
    instance: str | None
    home: Path


def run_unit(argv: Sequence[str]) -> None:
    """`--unit <name> [--instance <id>]`: exec a unit of the current release's unit table."""
    parser = argparse.ArgumentParser(description="Exec a unit of <home>/current/.meiva-units.")
    _ = parser.add_argument("--unit", required=True)
    _ = parser.add_argument("--instance", default=None)
    # The launcher is `<home>/bin/node_entry.py` (launchd passes its absolute path), so its home is
    # the directory above `bin`.
    _ = parser.add_argument("--home", type=Path, default=Path(__file__).parent.parent)
    args = parser.parse_args(list(argv), namespace=_UnitArgs())
    cmd, overlay, cwd = resolve_unit(args.home, args.unit, args.instance)
    os.chdir(cwd)
    os.execve(cmd[0], cmd, {**os.environ, **overlay})  # noqa: S606 - the release's own unit spec


class _EntryArgs(argparse.Namespace):
    home: Path
    config: Path | None
    module: str


def main(argv: Sequence[str]) -> None:
    if argv and (argv[0] == "--unit" or argv[0].startswith("--unit=")):
        run_unit(argv)
        return
    parser = argparse.ArgumentParser(
        description="Dynamic launchd entrypoint resolving <home>/current symlink."
    )
    _ = parser.add_argument("--home", type=Path, default=Path.home() / ".meiva" / "host")
    _ = parser.add_argument("--config", type=Path, default=None)
    _ = parser.add_argument("--module", default=HOST_RUNTIME_MODULE)
    args = _EntryArgs()
    _namespace, remaining = parser.parse_known_args(list(argv), namespace=args)
    if remaining and remaining[0] == "--":
        remaining = remaining[1:]
    python_bin, cmd, source_root = resolve_entry_target(
        args.home, config=args.config, extra_args=remaining, module=args.module
    )
    env = build_entry_env(os.environ, source_root=source_root, home=args.home)
    os.execve(str(python_bin), cmd, env)  # noqa: S606 - explicit validated release venv python


if __name__ == "__main__":
    main(sys.argv[1:])
