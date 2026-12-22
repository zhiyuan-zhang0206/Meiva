# meiva:note
# `scripts/provision/project_python.py` over a small checkout, with a stub `uv` that lists and
# installs what the test says. The fit interpreter is the real one running this test; an unfit one
# is a stub that refuses the probe.

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from scripts.provision.project_python import main, refusal

_REPO = Path(__file__).resolve().parents[3]
_FLOOR = "base/db/sqlite/write.py"
_UV = """\
#!/bin/sh
here="$(dirname "$0")"
echo "$*" >> "$here/calls"
case "$1 $2" in
  "python list") cat "$here/installed" ;;
  "python install") cp "$here/after-install" "$here/installed" ;;
  "--version ") echo "uv 0.0.1" ;;
esac
"""


class _Machine:
    def __init__(self, root: Path) -> None:
        self.checkout = root / "checkout"
        for rel in (".python-version", _FLOOR):
            target = self.checkout / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(_REPO / rel, target)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.home = root / "meiva-home"
        self.unfit = self._executable(
            root / "old/python3", "#!/bin/sh\necho 'linked SQLite is too old' >&2\nexit 1\n"
        )
        self._executable(self.bin / "uv", _UV)
        self.uv_has(installed=[], after_install=[])

    def _executable(self, path: Path, body: str) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        path.chmod(0o755)
        return str(path)

    def uv_has(self, *, installed: list[str], after_install: list[str]) -> None:
        for name, pythons in (("installed", installed), ("after-install", after_install)):
            listing = "".join(
                f"cpython-3.12-stub    {python} -> /elsewhere\n" for python in pythons
            )
            (self.bin / name).write_text(listing)

    # meiva:note
    # The path the script prints, for the environment of a process on this machine.
    def find(self, capfd: pytest.CaptureFixture[str]) -> tuple[str, str]:
        env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "MEIVA_HOME": str(self.home),
        }
        assert main([], env, repo=self.checkout) == 0
        captured = capfd.readouterr()
        return captured.out.strip(), captured.err

    def uv_calls(self) -> list[str]:
        return (self.bin / "calls").read_text().splitlines()


@pytest.fixture
def machine(tmp_path: Path) -> _Machine:
    return _Machine(tmp_path)


def test_an_unfit_python_is_passed_over_for_an_installed_fit_one(
    machine: _Machine, capfd: pytest.CaptureFixture[str]
) -> None:
    machine.uv_has(installed=[machine.unfit, sys.executable], after_install=[])

    python, log = machine.find(capfd)

    assert python == sys.executable
    assert f"not using {machine.unfit}: linked SQLite is too old" in log
    assert not any(call.startswith("python install") for call in machine.uv_calls())


def test_the_host_toolchain_is_used_before_uv_installs_anything(
    machine: _Machine, capfd: pytest.CaptureFixture[str]
) -> None:
    machine.uv_has(installed=[machine.unfit], after_install=[])
    toolchain = machine.home / "toolchains/python/bin/python3"
    toolchain.parent.mkdir(parents=True)
    toolchain.symlink_to(sys.executable)

    python, _ = machine.find(capfd)

    assert python == str(toolchain)
    assert not any(call.startswith("python install") for call in machine.uv_calls())


def test_uv_installs_one_when_nothing_on_the_machine_fits(
    machine: _Machine, capfd: pytest.CaptureFixture[str]
) -> None:
    machine.uv_has(installed=[machine.unfit], after_install=[machine.unfit, sys.executable])

    python, _ = machine.find(capfd)

    assert python == sys.executable


def test_a_uv_too_old_to_offer_a_fit_python_is_named_and_left_alone(
    machine: _Machine, capfd: pytest.CaptureFixture[str]
) -> None:
    machine.uv_has(installed=[machine.unfit], after_install=[machine.unfit])

    with pytest.raises(SystemExit, match=r"uv 0\.0\.1 could not install one\. Upgrade uv"):
        machine.find(capfd)

    assert not any(call.startswith("self") for call in machine.uv_calls())


def test_the_floor_is_the_one_the_write_stores_enforce(machine: _Machine) -> None:
    assert refusal(sys.executable, machine.checkout) is None
    owner = machine.checkout / _FLOOR
    owner.write_text(owner.read_text().replace("(3, 51, 3)", "(99, 0, 0)"))

    reason = refusal(sys.executable, machine.checkout)

    assert reason is not None and "is older than 99.0.0" in reason


def test_another_minor_series_is_refused(machine: _Machine) -> None:
    (machine.checkout / ".python-version").write_text("3.1\n")

    reason = refusal(sys.executable, machine.checkout)

    assert reason is not None and reason.endswith("is not 3.1")


@pytest.mark.parametrize(
    "caller", ["scripts/setup-worktree.sh", ".github/actions/uv-sync/action.yml"]
)
def test_worktrees_and_ci_both_ask_this_script(caller: str) -> None:
    text = (_REPO / caller).read_text()

    assert "provision/project_python.py" in text
    assert "sqlite_version" not in text
