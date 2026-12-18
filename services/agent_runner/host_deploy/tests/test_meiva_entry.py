from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from services.agent_runner.host_deploy.meiva_entry import LAUNCHER


def _point(link: Path, target: Path) -> Path:
    """Replace `link` with a symlink to `target`, as the cutover's `ln -sfn` and `mv -h` do."""
    link.parent.mkdir(parents=True, exist_ok=True)
    staged = link.with_name(link.name + ".new")
    staged.unlink(missing_ok=True)
    staged.symlink_to(target)
    _ = staged.replace(link)
    return link


def _path_entry(user: Path, current: Path) -> Path:
    return _point(user / ".local" / "bin" / "meiva", current / "bin" / "meiva")


def _release(root: Path, name: str, marker: str) -> Path:
    release = root / "releases" / name
    (release / "cli").mkdir(parents=True)
    (release / "cli" / "__init__.py").write_text("")
    (release / "cli" / "main.py").write_text(f"def entry():\n    print({marker!r})\n    return 0\n")
    (release / ".venv" / "bin").mkdir(parents=True)
    (release / ".venv" / "bin" / "python").symlink_to(sys.executable)
    entry = release / "bin" / "meiva"
    entry.parent.mkdir()
    _ = entry.write_text(LAUNCHER, encoding="utf-8")
    entry.chmod(0o755)
    return release


def test_the_entry_runs_its_own_release_through_the_path_link_and_follows_current(
    tmp_path: Path,
) -> None:
    host, user = tmp_path / "host", tmp_path / "user"
    first, second = _release(host, "rel-a", "release-a"), _release(host, "rel-b", "release-b")
    current = host / "current"
    link = user / ".local" / "bin" / "meiva"
    link.parent.mkdir(parents=True)
    _ = link.write_text("#!/old/source/.venv/bin/python\n")  # the retired entry being replaced

    def run() -> str:
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        return subprocess.run(  # noqa: S603
            [str(link)], capture_output=True, text=True, check=True, env=env, cwd=tmp_path
        ).stdout.strip()

    _ = _point(current, first)
    assert _path_entry(user, current) == link
    assert link.is_symlink() and run() == "release-a"

    _ = _point(current, second)
    assert run() == "release-b"  # no second link write: the PATH entry moves with `current`
    _ = _point(current, first)
    assert run() == "release-a"  # a rollback moves it back


def test_the_launcher_leaves_the_callers_working_directory_alone(tmp_path: Path) -> None:
    host, user, work = tmp_path / "host", tmp_path / "user", tmp_path / "elsewhere"
    release = _release(host, "rel-a", "unused")
    (release / "cli" / "main.py").write_text(
        "import os\n\ndef entry():\n    print(os.getcwd())\n    return 0\n"
    )
    work.mkdir()
    _ = _point(host / "current", release)
    link = _path_entry(user, host / "current")
    out = subprocess.run(  # noqa: S603
        [str(link)], capture_output=True, text=True, check=True, cwd=work
    ).stdout.strip()
    assert Path(out).resolve() == work.resolve()


# meiva:note
# `python -c` puts the working directory first on `sys.path`; without `-P` a `cli/` package in the
# caller's directory (a source checkout) would run instead of the release's own CLI.
def test_a_cli_package_in_the_working_directory_does_not_shadow_the_release(
    tmp_path: Path,
) -> None:
    host, user, checkout = tmp_path / "host", tmp_path / "user", tmp_path / "checkout"
    release = _release(host, "rel-a", "release-a")
    (checkout / "cli").mkdir(parents=True)
    (checkout / "cli" / "__init__.py").write_text("")
    (checkout / "cli" / "main.py").write_text("def entry():\n    print('checkout')\n    return 0\n")
    _ = _point(host / "current", release)
    link = _path_entry(user, host / "current")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    out = subprocess.run(  # noqa: S603
        [str(link)], capture_output=True, text=True, check=True, cwd=checkout, env=env
    ).stdout.strip()
    assert out == "release-a"
