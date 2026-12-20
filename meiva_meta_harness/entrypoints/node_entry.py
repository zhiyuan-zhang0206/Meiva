# INVARIANT: launchd starts this file with the bare toolchain Python (no venv, no PYTHONPATH), so it
# must stay 100% stdlib: never import a third-party package or any module from this repository.
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

HOST_RUNTIME_MODULE = "meiva_meta_harness.agent_host.invocation.host_runtime"
HOST_RUNTIME_PATH = Path(*HOST_RUNTIME_MODULE.split("."))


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
        config_path = (resolved_home / "host.json") if config is None else config.resolve()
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
    """The plist recipe owns the environment; this adds only the release's import path.

    `MEIVA_NODE_HOME` names the host home the entry resolved; `MEIVA_HOME` is the distinct
    Meiva data root and is never overloaded with the host home here.
    """
    env = dict(base_env)
    prior_pp = env.get("PYTHONPATH", "")
    parts = [str(source_root)]
    if prior_pp:
        parts.append(prior_pp)
    env["PYTHONPATH"] = os.pathsep.join(parts)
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
    python_bin, cmd, source_root = resolve_entry_target(
        args.home, config=args.config, extra_args=remaining, module=args.module
    )
    env = build_entry_env(os.environ, source_root=source_root, home=args.home)
    os.execve(str(python_bin), cmd, env)  # noqa: S606 - explicit validated release venv python


if __name__ == "__main__":
    main(sys.argv[1:])
