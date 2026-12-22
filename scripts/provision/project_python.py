"""Print the interpreter this checkout's `.venv` is built on.

    python3 scripts/provision/project_python.py                 find one, installing it if needed
    python3 scripts/provision/project_python.py --check PYTHON  exit 1 with the reason it is unfit

`scripts/setup-worktree.sh` and `.github/actions/uv-sync` both ask here, so a development
worktree and CI accept the same interpreters: the minor series `.python-version` names, linked
against a SQLite the write stores accept (`base/db/sqlite/write.py` owns that floor).

An interpreter already on the machine wins: uv's own first, then the one the Meiva host install
keeps under `$MEIVA_HOME/toolchains/python`. Only when none qualifies does uv install its newest.
An old uv may know no patch release new enough; that is an error naming the uv version, because
upgrading uv is the machine owner's decision.
"""

# meiva:note
# It runs before the checkout has an environment, under whatever `python3` is on PATH (3.9 on
# macOS), so it is stdlib only and keeps `annotations`.
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

# meiva:note
# Run by the interpreter under test, which alone knows the SQLite it links and is new enough to
# run the store module. By path, because an environment's editable install may resolve `base` to
# another checkout.
_PROBE = """\
import platform, runpy, sqlite3, sys
floor_owner, series = sys.argv[1:]
if not f"{platform.python_version()}.".startswith(f"{series}."):
    sys.exit(f"Python {platform.python_version()} is not {series}")
try:
    runpy.run_path(floor_owner)["verify_sqlite_version"](sqlite3.sqlite_version_info)
except RuntimeError as exc:
    sys.exit(f"Python {platform.python_version()}: {exc}")
"""


def _series(repo: Path) -> str:
    return (repo / ".python-version").read_text(encoding="utf-8").strip()


# meiva:note
# Why `python` cannot carry the environment of the checkout at `repo`, or None when it can.
def refusal(python: str, repo: Path) -> str | None:
    try:
        done = subprocess.run(  # noqa: S603 — a fixed program under the interpreter being judged
            [
                python,
                "-I",
                "-B",
                "-c",
                _PROBE,
                str(repo / "base/db/sqlite/write.py"),
                _series(repo),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return str(exc)
    if done.returncode == 0:
        return None
    return (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1]


def _candidates(env: Mapping[str, str], repo: Path) -> Iterator[str]:
    listed = subprocess.run(  # noqa: S603 — fixed uv argv
        ["uv", "python", "list", "--only-installed", _series(repo)],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout
    # Each line is `<build key>  <path>[ -> <link target>]`.
    for line in listed.splitlines():
        yield line.split(maxsplit=1)[1].split(" -> ")[0]
    home = Path(env.get("MEIVA_HOME") or Path.home() / ".meiva")
    toolchain = home / "toolchains/python/bin/python3"
    if toolchain.exists():
        yield str(toolchain)


def _first_fit(env: Mapping[str, str], repo: Path) -> str | None:
    for python in _candidates(env, repo):
        reason = refusal(python, repo)
        if reason is None:
            return python
        print(f"not using {python}: {reason}", file=sys.stderr)
    return None


def find(environ: Mapping[str, str], repo: Path) -> str:
    """The first installed interpreter that fits, else the one uv installs; exits when neither."""
    # meiva:note
    # Only uv's standalone builds: a macOS framework Python starts through a stub launcher.
    env = {**environ, "UV_PYTHON_PREFERENCE": "only-managed"}
    python = _first_fit(env, repo)
    if python is not None:
        return python
    print(f"installing Python {_series(repo)} with uv", file=sys.stderr)
    install = ["uv", "python", "install", "--upgrade", _series(repo)]
    installed = subprocess.run(install, env=env, stdout=sys.stderr, check=False)  # noqa: S603
    python = _first_fit(env, repo) if installed.returncode == 0 else None
    if python is not None:
        return python
    version = subprocess.run(
        ["uv", "--version"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    raise SystemExit(
        f"✖ no Python {_series(repo)} with a new enough SQLite is installed, and {version} could not "
        "install one. Upgrade uv on this machine, then rerun; nothing here upgrades it."
    )


def main(argv: list[str], environ: Mapping[str, str], *, repo: Path = _REPO) -> int:
    if not argv:
        print(find(environ, repo))
        return 0
    if len(argv) != 2 or argv[0] != "--check":
        print(__doc__, file=sys.stderr)
        return 2
    reason = refusal(argv[1], repo)
    if reason is not None:
        print(f"{argv[1]}: {reason}", file=sys.stderr)
    return 0 if reason is None else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
