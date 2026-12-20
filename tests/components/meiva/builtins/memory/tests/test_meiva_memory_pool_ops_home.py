# meiva:note
# `pool_ops.py` takes the home values its caller resolved: `pool_dir(home)` and
# `machine_name(environ=..., user_home=...)`.
#
# `meiva_builtins/features/memory/pool_ops.py` is imported by the consolidation scripts under
# `skills/scripts/` (`consolidate.py`, `steward.py`, `arbiter_merge.py`, `gen_indexes.py`,
# `rebuild_memory_index.py`) as `meiva_builtins.features.memory.pool_ops`, so a run needs the
# checkout's venv (`meiva_builtins` importable). Each script resolves the home at its entry with
# `base.paths.home.resolve_meiva_home` (`$MEIVA_HOME`, else `~/.meiva`, which builds no Settings);
# the child process these tests run does the same and hands it to `pool_ops`. `pool_dir()` is
# a write path (git commit + push to the pool), so the
# default-home cases run under a fake HOME: nothing here can touch the user's real `~/.meiva`.
#
# Runs `pool_ops.py` in a subprocess with a from-scratch environment (like
# `test_meiva_memory_steward_guard.py`'s `env = os.environ.copy()` pattern): the scripts run as
# their own processes, so a real process environment is the seam.

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_CHILD = Path(__file__).with_name("child_pool_ops.py")


def _run(
    fn: str, env_overrides: dict[str, str], home: Path | None = None, *args: str
) -> subprocess.CompletedProcess[str]:
    # Start from a clean slate: no inherited MEIVA_* leaks from this test's own
    # process, so each case's environment is exactly what it declares.
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEIVA_")}
    if home is not None:
        env["HOME"] = str(home)
    env |= env_overrides
    return subprocess.run(  # noqa: S603 — fixed argv, repository-owned driver script
        [sys.executable, str(_CHILD), fn, *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_the_pool_follows_the_home_variable_after_import(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"

    res = _run("follows_variable", {}, None, str(first), str(second))

    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines() == [
        f"{first / 'vault' / 'memory'} {first / 'vault' / 'memory'}",
        f"{second / 'vault' / 'memory'} {second / 'vault' / 'memory'}",
    ]


def test_pool_dir_is_under_the_default_home_when_meiva_home_is_unset(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    res = _run("pool_dir", {}, home=fake_home)

    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(fake_home / ".meiva" / "vault" / "memory")


def test_pool_dir_is_relative_to_the_explicit_home(tmp_path: Path) -> None:
    home = tmp_path / "dev-cluster-home"

    res = _run("pool_dir", {"MEIVA_HOME": str(home)})

    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(home / "vault" / "memory")


def test_machine_name_short_circuits_on_its_own_env_var() -> None:
    """MEIVA_MACHINE_NAME alone is enough — no home file is read for this path."""
    res = _run("machine_name", {"MEIVA_MACHINE_NAME": "testbox"})

    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "testbox"


def test_machine_name_reads_the_default_homes_host_json_when_meiva_home_is_unset(
    tmp_path: Path,
) -> None:
    fake_home = tmp_path / "home"
    host_home = fake_home / ".meiva" / "host"
    host_home.mkdir(parents=True)
    (host_home / "host.json").write_text('{"node": "planted-host"}\n')
    (host_home / ".env").write_text("MEIVA_MACHINE_NAME=from-dotenv\n")

    res = _run("machine_name", {}, home=fake_home)

    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "planted-host"


def test_machine_name_reads_the_node_home_environment(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    custom = tmp_path / "custom-host"
    custom.mkdir()
    (custom / "host.json").write_text('{"node": "custom-host"}\n')

    res = _run(
        "machine_name",
        {"MEIVA_NODE_HOME": str(custom), "MEIVA_HOME": str(fake_home / ".meiva")},
        home=fake_home,
    )

    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "custom-host"


def test_machine_name_refuses_when_nothing_names_the_machine(tmp_path: Path) -> None:
    """A `machine_name` file older homes kept is not read, and there is no made-up
    fallback: the steward would push under `machine-unknown`."""
    fake_home = tmp_path / "home"
    host_home = fake_home / ".meiva" / "host"
    host_home.mkdir(parents=True)
    (host_home / "machine_name").write_text("planted-runner\n")
    (host_home / ".env").write_text("MEIVA_MACHINE_NAME=planted-runner\n")

    res = _run("machine_name", {}, home=fake_home)

    assert res.returncode != 0
    assert "MEIVA_MACHINE_NAME" in res.stderr
    assert res.stdout.strip() == ""


# ── import side effects (path_imports refactor, pool_ops now a plugin submodule) ──


def test_importing_pool_ops_as_a_plain_module_loads_no_sibling_submodule() -> None:
    """Importing `meiva_builtins.features.memory.pool_ops` as a plain module
    (the way the consolidation scripts do) must not
    pull in the plugin's declaration surface (`plugin.py`, `sdk.py`,
    `meiva_meta_harness.py`, ...) as a side effect. `meiva_builtins/__init__.py` and
    `meiva_builtins/features/memory/__init__.py` are both side-effect-free
    (no imports, no declarations),
    which this fresh-subprocess import locks in."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEIVA_")}
    res = subprocess.run(  # noqa: S603 — fixed argv, repository-owned driver script
        [sys.executable, str(_CHILD), "import_side_effects"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )

    assert res.returncode == 0, res.stderr
    loaded = [m for m in res.stdout.strip().split(",") if m]
    # The import chain always registers each parent package too (Python's own
    # import machinery, not a side effect of this module); no OTHER submodule
    # (plugin.py, sdk.py, meiva_meta_harness.py, setup.py, ...) may appear.
    assert loaded == [
        "meiva_builtins.features.memory",
        "meiva_builtins.features.memory.pool_ops",
    ]
