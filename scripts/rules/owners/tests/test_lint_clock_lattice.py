# meiva:note
# `scripts/rules/owners/clock_lattice.py` — the lattice-vocabulary placement invariant.
#
# A module-level constant whose name carries lattice vocabulary (STALL / GRACE /
# REAP / BUDGET / WEDGED / NO_PROGRESS / LAUNCH_CONFIRM / LEASE_TTL / LEASE_RENEW /
# SCAN_INTERVAL) must live in a lattice family module, be an alias of a registered clock, or carry an explicit exemption.
# A bare `_SOME_REAP_GRACE_S = 100` in a new module is the 2026-07-30 spawn
# incident's seedling — the name reads as part of the lattice while nothing knows
# its neighbours.

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from scripts.rules.meizel_adapter import parse_roles, select_packages
from scripts.rules.owners import clock_lattice
from scripts.rules.owners import clock_lattice_cli as _lint

# meiva:note
# This repository's own roles.
_SCAN_DIRS = select_packages(
    parse_roles(
        (Path(__file__).resolve().parents[4] / "meizel.toml").read_text(encoding="utf-8"),
        label="meizel.toml",
    ),
    "application",
    "standalone",
    "tooling",
)
_TEST_CLOCKS = frozenset({"ROLLOUT_NO_PROGRESS_S"})
_FAMILY = ("base/native_process/stop_timing.py",)
_INDEPENDENT = {
    ("base/host/proc.py", "_TERMINATE_GRACE_S"): "independent: TERM->KILL ladder, no neighbour",
}


# meiva:note
# The lattice a test hands the rule: a declaration of this fixture tree, never the repository's.
def _lattice(
    *,
    family: tuple[str, ...] = _FAMILY,
    independent: dict[tuple[str, str], str] | None = None,
    registered: frozenset[str] = _TEST_CLOCKS,
) -> clock_lattice.Lattice:
    return clock_lattice.Lattice(
        family, _INDEPENDENT if independent is None else independent, registered
    )


_TEST_LATTICE = _lattice()


@pytest.fixture()
def scan_tmp(tmp_path: Path) -> Path:
    """Scratch tree root so fixtures never touch the real repo."""
    return tmp_path


def _write(scan_tmp: Path, rel: str, body: str) -> Path:
    p = scan_tmp / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return p


def _errors(scan_tmp: Path, rel: str, body: str) -> list[str]:
    p = _write(scan_tmp, rel, body)
    return _lint.scan_file(p, repo_root=scan_tmp, lattice=_TEST_LATTICE)


def test_bare_lattice_clock_outside_family_is_rejected(scan_tmp: Path) -> None:
    errs = _errors(
        scan_tmp,
        "ops/somewhere.py",
        """
        _SOME_REAP_GRACE_S = 100.0
        """,
    )
    assert len(errs) == 1
    assert "ops/somewhere.py:2" in errs[0]
    assert "_SOME_REAP_GRACE_S" in errs[0]


def test_family_module_definition_is_allowed(scan_tmp: Path) -> None:
    errs = _errors(
        scan_tmp,
        "base/native_process/stop_timing.py",
        """
        CONTROLLER_SCAN_INTERVAL_S = 30.0
        """,
    )
    assert errs == []


def test_alias_of_registered_clock_is_allowed(scan_tmp: Path) -> None:
    errs = _errors(
        scan_tmp,
        "ops/controllers/stalled_rollout.py",
        """
        _ROLLOUT_STALL_TIMEOUT_S: float = ROLLOUT_NO_PROGRESS_S
        """,
    )
    assert errs == []


def test_exempt_clock_is_allowed(scan_tmp: Path) -> None:
    errs = _errors(
        scan_tmp,
        "base/host/proc.py",
        """
        _TERMINATE_GRACE_S = 3.0
        """,
    )
    assert errs == []


# meiva:note
# A typo'd explicit path must fail the gate, not die in a bare traceback.
def test_explicit_missing_target_is_an_error(
    scan_tmp: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _write(scan_tmp, "ok.py", "value = 1\n")
    missing = tmp_path / "typo.py"
    assert (
        _lint.main([str(missing)], scan_dirs=_SCAN_DIRS, repo_root=scan_tmp, lattice=_TEST_LATTICE)
        == 1
    )
    assert str(missing) in capsys.readouterr().err
    assert (
        _lint.main(
            [str(good), str(missing)],
            scan_dirs=_SCAN_DIRS,
            repo_root=scan_tmp,
            lattice=_TEST_LATTICE,
        )
        == 1
    )


# meiva:note
# --- stale allowlist entries fail a full scan ---------------------------------


# meiva:note
# Only the argument-free full scan (pre-commit, CI) judges the allowlists.
def test_full_scan_fails_on_a_stale_family_module(
    scan_tmp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for scan_dir in _SCAN_DIRS:
        (scan_tmp / scan_dir).mkdir(parents=True, exist_ok=True)
    assert (
        _lint.main(
            [],
            scan_dirs=_SCAN_DIRS,
            repo_root=scan_tmp,
            lattice=_lattice(family=("base/retired_timing.py",), independent={}),
        )
        == 1
    )
    assert "stale FAMILY_MODULES entry" in capsys.readouterr().err
    ok = _write(scan_tmp, "ok.py", "value = 1\n")
    assert (
        _lint.main(
            [str(ok)],
            scan_dirs=_SCAN_DIRS,
            repo_root=scan_tmp,
            lattice=_lattice(family=("base/retired_timing.py",), independent={}),
        )
        == 0
    )


# meiva:note
# An exemption is judged by what the rule would say without it: a name that is still defined but no
# longer read as a clock needs no entry.
@pytest.mark.parametrize(
    ("body", "stale"),
    [
        ("BUDGET = 8192\n", False),
        ('BUDGET = "budget"\n', True),
        ("BUDGET = ROLLOUT_NO_PROGRESS_S\n", True),
        ("OTHER = 8192\n", True),
    ],
)
def test_an_exemption_that_silences_nothing_is_stale(
    scan_tmp: Path, body: str, stale: bool
) -> None:
    _write(scan_tmp, "ops/turn_end.py", body)
    lattice = _lattice(family=(), independent={("ops/turn_end.py", "BUDGET"): "not a clock"})
    errors = _lint.stale_entries(scan_tmp, lattice)
    assert [("stale INDEPENDENT_CLOCKS entry BUDGET" in error) for error in errors] == [
        True
    ] * stale


# meiva:note
# ── which constants are clocks ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        "_FOO_STALL_S = 5\n",
        "STALL_TIMEOUT = 10\n",
        "_POLL_GRACE_S: float = 2 * MINUTE\n",
        "_POLL_GRACE = timedelta(seconds=5)\n",
        "_POLL_GRACE_S = SOME_OTHER_S\n",
        "DOCUMENT_BUDGET_BYTES = 65536\n",
    ],
)
def test_a_constant_that_may_hold_a_clock_is_rejected(scan_tmp: Path, body: str) -> None:
    assert len(_errors(scan_tmp, "ops/constant.py", body)) == 1, body


@pytest.mark.parametrize(
    "body",
    [
        '_INSTALLED_SCRIPT = ".meiva/run.sh"\n',
        "_INSTALL_TIMEOUT_S = 5\n",
        'BUDGET = "budget"\n',
        'GRACE_LABEL = f"{NAME} grace"\n',
        "_STALL_HANDLER = None\n",
        "REAP_ORPHANS = True\n",
    ],
)
def test_another_word_or_a_literal_that_is_no_number_is_not_a_clock(
    scan_tmp: Path, body: str
) -> None:
    assert _errors(scan_tmp, "ops/constant.py", body) == [], body


# meiva:note
# ── values bound to a clock name ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        "def go(cfg):\n    return cfg(startup_grace_s=30)\n",
        "class Box:\n    grace_s = 7\n",
    ],
)
def test_every_way_of_binding_a_literal_counts(scan_tmp: Path, body: str) -> None:
    assert _errors(scan_tmp, "ops/bound.py", body), body


@pytest.mark.parametrize(
    "body",
    [
        "def go(cfg, config):\n    return cfg(startup_grace_s=config.startup_grace_s)\n",
        "def go(cfg):\n    return cfg(install_count=3, installation=9, breakfast_s=1)\n",
    ],
)
def test_a_reference_a_missing_default_or_another_word_defines_nothing(
    scan_tmp: Path, body: str
) -> None:
    assert _errors(scan_tmp, "ops/not_bound.py", body) == [], body


# meiva:note
# The rule takes its scan directories from the shell, so the module itself must not report a pass
# when something still starts it: a stale local hook or script would read green from an empty run.
def test_the_rule_module_refuses_to_start_itself() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "scripts.rules.owners.clock_lattice"],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path(__file__).resolve().parents[3],
    )
    assert result.returncode != 0
    assert "clock_lattice_cli" in result.stderr
