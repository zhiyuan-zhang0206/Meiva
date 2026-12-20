# INVARIANT: launchd starts this file with the bare toolchain Python (no venv, no PYTHONPATH), so it
# must stay 100% stdlib: never import a third-party package or any module from this repository.
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

ISOLATED_MODULE_FLAGS = ("-I", "-B", "-X", "utf8", "-m")
HOST_RUNTIME_MODULE = "meiva_meta_harness.deploy_tools.composition.host_runtime"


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
    venv = release_root / ".venv"
    venv_python = venv / "bin" / "python"
    if venv.is_symlink() or not (venv / "pyvenv.cfg").is_file() or not venv_python.is_file():
        raise FileNotFoundError(f"Release virtualenv python not found under {release_root}")
    isolated = [str(venv_python), *ISOLATED_MODULE_FLAGS, module]
    if module == HOST_RUNTIME_MODULE:
        config_path = (resolved_home / "host.json") if config is None else config.resolve()
        cmd = [
            *isolated,
            "--home",
            str(resolved_home),
            "--config",
            str(config_path),
            *extra_args,
        ]
    else:
        cmd = [*isolated, *extra_args]
    return venv_python, cmd, release_root


def build_entry_env(base_env: Mapping[str, str], *, home: Path) -> dict[str, str]:
    env = dict(base_env)
    env.pop("PYTHONPATH", None)
    env["MEIVA_NODE_HOME"] = str(home.resolve())
    return env


class _EntryArgs(argparse.Namespace):
    home: Path
    config: Path | None
    module: str


def main(argv: Sequence[str]) -> None:
    parser = argparse.ArgumentParser(
        description="Dynamic launchd entrypoint resolving <home>/current symlink."
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--config", type=Path, default=None)
    _ = parser.add_argument("--module", default=HOST_RUNTIME_MODULE)
    args = _EntryArgs()
    _namespace, remaining = parser.parse_known_args(list(argv), namespace=args)
    if remaining and remaining[0] == "--":
        remaining = remaining[1:]
    python_bin, cmd, _release_root = resolve_entry_target(
        args.home, config=args.config, extra_args=remaining, module=args.module
    )
    env = build_entry_env(os.environ, home=args.home)
    os.execve(str(python_bin), cmd, env)  # noqa: S606 - explicit validated release venv python


if __name__ == "__main__":
    main(sys.argv[1:])
