"""Install the canonical lock through a host index without rewriting its pins.

    python meiva_meta_harness/cli/python_install.py --locked --inexact [--no-dev] [--verbose]

Only the exported, temporary requirements are passed to the mirror. uv retains
responsibility for lock freshness, dependency groups, markers, artifact hashes,
and isolated editable builds. No second committed lock or resolver is introduced.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

# Fresh installs have no editable package; PYTHONSAFEPATH also excludes cwd.
# Resolve imports from this trusted checkout, including in updater staging trees.
if __name__ == "__main__":
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from base.toolchain.python_lock import violations
from meiva_meta_harness.cli._python_index import PYPI_INDEX, python_index

# These settings would redirect the target or change the lock's selected pins.
# Transport/cache/TLS environment settings remain inherited; machine files are not replayed.
_IGNORED_ENV = {
    "VIRTUAL_ENV",
    "UV_CONFIG_FILE",
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "UV_WORKING_DIR",
    "UV_INDEX",
    "UV_EXTRA_INDEX_URL",
    "UV_INDEX_URL",
    "UV_DEFAULT_INDEX",
    "UV_FROZEN",
    "UV_LOCKED",
    "UV_COMPILE_BYTECODE",
    "UV_NO_VERIFY_HASHES",
    "UV_OVERRIDE",
    "UV_CONSTRAINT",
    "UV_EXCLUDE",
}


class UvRunner(Protocol):
    """Execute one uv step; the native updater supplies its shared deadline."""

    def __call__(
        self, argv: list[str], repo: Path, env: dict[str, str], *, discard_stdout: bool = False
    ) -> int: ...


def _run(argv: list[str], repo: Path, env: dict[str, str], *, discard_stdout: bool = False) -> int:
    # The standalone installer is foreground; updates inject a bounded uv runner.
    return subprocess.run(  # noqa: S603 — fixed uv argv
        argv,
        cwd=repo,
        env=env,
        check=False,
        stdout=subprocess.DEVNULL if discard_stdout else None,
    ).returncode


def configured_env(environment: Mapping[str, str], mirror_env: Path | None) -> dict[str, str]:
    """Real single-index environment settings override the entire saved profile."""
    configured = dict(environment)
    if (
        mirror_env is not None
        and mirror_env.is_file()
        and not {"UV_DEFAULT_INDEX", "UV_INDEX_URL"}.intersection(configured)
    ):
        for line in mirror_env.read_text().splitlines():
            key, separator, value = line.partition("=")
            key = key.strip()
            if separator and key in {"UV_DEFAULT_INDEX", "UV_INDEX_URL"} and key not in configured:
                tokens = shlex.split(value, comments=True)
                if len(tokens) != 1:
                    raise ValueError("Invalid Python index entry in mirror.env")
                configured[key] = tokens[0]
    return configured


def _python_request(repo: Path, interpreter: str | None) -> str:
    """The interpreter a created environment gets: the caller's, else the checkout pin.

    ``--no-config`` also makes uv ignore ``.python-version`` and fall back to
    ``requires-python``, which admits any newer minor a host happens to have.
    """
    return interpreter or (repo / ".python-version").read_text().strip()


def _reported_version(python: Path, env: dict[str, str]) -> str:
    """The version the interpreter itself reports; directory names and pyvenv.cfg can lie."""
    return subprocess.run(  # noqa: S603 — the checkout's own virtualenv interpreter
        [str(python), "-I", "-c", "import platform; print(platform.python_version())"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()


def remove_checkout_venv(repo: Path) -> None:
    """Delete only the checkout's own real `.venv` directory, never a link's target."""
    venv = repo / ".venv"
    if venv.is_symlink() or venv.resolve(strict=True).parent != repo.resolve(strict=True):
        raise ValueError(f"Refusing to remove {venv}: it is not this checkout's own directory")
    shutil.rmtree(venv)


def _mirror_environment(
    repo: Path,
    target: Path,
    interpreter: str | None,
    request: str,
    env: dict[str, str],
    run: UvRunner,
) -> int:
    """Create the mirror target on the pin, recreating one off the declared pin.

    Native sync recreates a drifted environment itself. An explicit interpreter
    is the caller's choice; only the checkout's declared pin is enforced here.
    """
    create = ["uv", "venv", "--no-config", "--python", request, str(repo / ".venv")]
    if not target.exists():
        return run(create, repo, env)
    if interpreter:
        return 0
    current = _reported_version(target, env)
    if f"{current}.".startswith(f"{request}."):
        return 0
    print(
        f"Recreating {repo / '.venv'}: Python {current} -> {request} (.python-version)",
        file=sys.stderr,
        flush=True,
    )
    remove_checkout_venv(repo)
    return run(create, repo, env)


def _export_requirements(
    repo: Path,
    env: dict[str, str],
    requirements: Path,
    flags: list[str],
    python_args: list[str],
    *,
    offline_export: bool,
    run: UvRunner,
) -> int:
    def run_export(*, offline: bool) -> int:
        offline_flag = ["--offline"] if offline else []
        return run(
            [
                "uv",
                "export",
                "--locked",
                *offline_flag,
                "--no-config",
                "--no-header",
                "--output-file",
                str(requirements),
                *flags,
                *python_args,
            ],
            repo,
            env,
            discard_stdout=True,
        )

    result = run_export(offline=True)
    if result == 0 or offline_export:
        return result
    # A newly bumped locked wheel (for example a direct URL) can miss the local
    # cache during worktree bootstrap; retry once with `--locked` intact.
    return run_export(offline=False)


def install(
    repo: Path,
    *,
    no_dev: bool = False,
    compile_bytecode: bool = True,
    offline_export: bool = True,
    verbose: bool = False,
    interpreter: str | None = None,
    reinstall_package: str | None = None,
    mirror_env: Path | None = None,
    run: UvRunner = _run,
    environment: Mapping[str, str] = os.environ,
    user_home: Path,
    platform: str,
) -> int:
    """Validate first, then install into this checkout's own inexact environment."""
    if (repo / ".venv").is_symlink():
        raise ValueError("The checkout virtualenv must be a real directory, not a symlink")
    errors = violations((repo / "uv.lock").read_text(encoding="utf-8"))
    if errors:
        raise ValueError("Noncanonical uv.lock; restore the committed PyPI lock before installing")
    configured = configured_env(environment, mirror_env)
    index = python_index(repo, configured, user_home=user_home, platform=platform)
    env = {key: value for key, value in configured.items() if key not in _IGNORED_ENV}
    flags = (["--no-dev"] if no_dev else []) + (["--verbose"] if verbose else [])
    python_args = ["--python", interpreter] if interpreter else []
    # meiva:note
    # Bytecode compilation is explicit on every install step (`--compile-bytecode` by default,
    # `--no-compile-bytecode` for ephemeral worktrees): `--no-config` makes uv ignore `[tool.uv]`,
    # and `UV_COMPILE_BYTECODE` in the caller's environment must not override the chosen mode.
    # Only steps that can create the environment carry the pin; the universal offline export must
    # not need the pinned interpreter before uv can fetch it.
    # meiva:link meiva_meta_harness/cli/docs/python-install.md
    bytecode_flag = "--compile-bytecode" if compile_bytecode else "--no-compile-bytecode"
    request = _python_request(repo, interpreter)
    pinned = ["--python", request]
    # uv sync can recreate an interpreter-drifted venv before checking freshness.
    # Export validates the manifest without synchronizing the target environment.
    with tempfile.TemporaryDirectory(prefix="meiva-python-lock-") as temporary:
        requirements = Path(temporary) / "requirements.txt"
        env["UV_DEFAULT_INDEX"] = PYPI_INDEX
        result = _export_requirements(
            repo,
            env,
            requirements,
            flags,
            python_args,
            offline_export=offline_export,
            run=run,
        )
        if result:
            return result
        if index == PYPI_INDEX:
            return _sync_from_pypi(
                repo, env, [bytecode_flag, *flags, *pinned], reinstall_package, run
            )
        return _install_from_mirror(
            repo,
            env,
            index=index,
            requirements=requirements,
            interpreter=interpreter,
            request=request,
            bytecode_flag=bytecode_flag,
            verbose=verbose,
            reinstall_package=reinstall_package,
            run=run,
        )


def _sync_from_pypi(
    repo: Path,
    env: dict[str, str],
    flags: list[str],
    reinstall_package: str | None,
    run: UvRunner,
) -> int:
    env["UV_DEFAULT_INDEX"] = PYPI_INDEX
    reinstall = ["--reinstall-package", reinstall_package] if reinstall_package else []
    return run(
        [
            "uv",
            "sync",
            "--locked",
            "--inexact",
            "--no-config",
            *flags,
            *reinstall,
        ],
        repo,
        env,
    )


def _install_from_mirror(
    repo: Path,
    env: dict[str, str],
    *,
    index: str,
    requirements: Path,
    interpreter: str | None,
    request: str,
    bytecode_flag: str,
    verbose: bool,
    reinstall_package: str | None,
    run: UvRunner,
) -> int:
    """Install the exported hashes, then the git pins and local projects, through a mirror."""
    target = repo / ".venv" / "bin/python"
    result = _mirror_environment(repo, target, interpreter, request, env, run)
    if result:
        return result
    env["UV_DEFAULT_INDEX"] = index
    common = [
        "uv",
        "pip",
        "install",
        "--no-config",
        bytecode_flag,
        "--python",
        str(target),
        "--no-deps",
    ]
    if verbose:
        common.append("--verbose")
    reinstall = ["--reinstall-package", reinstall_package] if reinstall_package else []
    hashed, direct = split_direct_references(requirements.read_text(encoding="utf-8"))
    requirements.write_text(hashed, encoding="utf-8")
    result = run(
        [*common, "--require-hashes", "--requirements", str(requirements), *reinstall],
        repo,
        env,
    )
    if result:
        return result
    for reference in direct:
        result = run([*common, *reference, *reinstall], repo, env)
        if result:
            return result
    return 0


# meiva:note
# uv exports two kinds of requirement without an artifact hash, and `--require-hashes` refuses a
# file that holds either: a git pin (`name @ git+<url>@<sha>`), whose full commit id already names
# its content, and a local directory (`-e ./packaging/mh`, or `-e .` for a root that is itself a
# package), whose content is the source being installed. Each is one line with no continuation, is
# split out and is installed on its own. Everything else, including a remote requirement or a local
# archive that lost its hash, stays in the hash-checked file, where uv refuses it.
# meiva:link meiva_meta_harness/cli/docs/python-install.md
def split_direct_references(text: str) -> tuple[str, list[list[str]]]:
    """Split a uv export into its hash-checked text and the `uv pip install` arguments of the rest."""
    hashed: list[str] = []
    direct: list[list[str]] = []
    for line in text.splitlines(keepends=True):
        requirement = line.strip()
        if line.startswith("-e "):
            direct.append(["--editable", requirement.removeprefix("-e ")])
        elif _is_unhashed_reference(line):
            direct.append([requirement])
        else:
            hashed.append(line)
    return "".join(hashed), direct


def _is_unhashed_reference(line: str) -> bool:
    if line.startswith((" ", "#")) or line.rstrip().endswith("\\"):
        return False
    target = line.partition(" ; ")[0].strip()
    if " @ git+" in target:
        return True
    is_local = target.startswith(("./", "../", "/", "file://")) or " @ file://" in target
    return is_local and not target.endswith((".whl", ".zip", ".tar.gz"))


# meiva:note
# The options of `main`, as the typed namespace argparse fills in: this file is the dependency-free
# bootstrap, so it declares the attributes on a `Namespace` subclass instead of reading them as `Any`.
class _Arguments(argparse.Namespace):
    repo: Path
    no_dev: bool
    compile_bytecode: bool
    offline_export: bool
    verbose: bool
    python: str | None
    reinstall_package: str | None
    mirror_env: Path | None


def main() -> int:
    """Dependency-free entry point for locked source-development dependencies."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--locked", action="store_true", help="Always enforced")
    parser.add_argument("--inexact", action="store_true", help="Always enforced")
    parser.add_argument("--no-dev", action="store_true")
    parser.add_argument("--compile-bytecode", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--offline-export", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--python")
    parser.add_argument("--reinstall-package")
    parser.add_argument("--mirror-env", type=Path)
    args = parser.parse_args(namespace=_Arguments())
    try:
        return install(
            args.repo.resolve(),
            no_dev=args.no_dev,
            compile_bytecode=args.compile_bytecode,
            offline_export=args.offline_export,
            verbose=args.verbose,
            interpreter=args.python,
            reinstall_package=args.reinstall_package,
            mirror_env=args.mirror_env,
            user_home=Path.home(),
            platform=sys.platform,
        )
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Python installation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
