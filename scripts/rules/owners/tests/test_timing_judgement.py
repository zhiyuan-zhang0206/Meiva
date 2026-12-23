from __future__ import annotations

from pathlib import Path

import pytest

from scripts.rules.owners import timing_judgement as _rule
from scripts.rules.owners import timing_judgement_cli as _lint

_NEW_SITE = (
    "import time\n"
    "\n"
    "def test_reports_progress() -> None:\n"
    "    started = time.monotonic()\n"
    "    work()\n"
    "    elapsed = time.monotonic() - started\n"
    "    assert elapsed < 0.5\n"
)


def _findings(src: str, rel: str = "tests/test_probe.py") -> list[str]:
    return [message for _, message in _rule.findings_in_source(src, rel)]


# meiva:note
# The negative control the rule is judged by: the exact assertion a probe defect kept green under the
# defect it was written to catch.
def test_an_upper_bound_on_a_measured_duration_is_a_finding() -> None:
    found = _findings(_NEW_SITE)
    assert len(found) == 1
    assert "test_reports_progress" in found[0]
    assert "elapsed < 0.5" in found[0]


# meiva:note
# The same read imported by name: `from time import monotonic` is `time.monotonic()` with the owner
# dropped, and it must be judged the same way — a 30 s settle deadline spelled this way
# was invisible to the rule.
def test_a_clock_imported_by_name_is_a_wall_clock() -> None:
    src = (
        "from time import monotonic\n"
        "\n"
        "def test_wait() -> None:\n"
        "    started = monotonic()\n"
        "    assert monotonic() - started < 2.0\n"
    )
    assert len(_findings(src)) == 1


# meiva:note
# The positive control: the marker buys silence on the line it sits on and on the line below it, and
# only there -- a marker two lines up is about something else. `_ASSERT_LINE` is the index of
# `    assert elapsed < 0.5` inside `_NEW_SITE`.
_ASSERT_LINE = 6


def test_the_marker_on_the_asserts_own_line_silences_it() -> None:
    lines = _NEW_SITE.splitlines()
    lines[_ASSERT_LINE] += "  # timing-guard: only catches a hang"
    assert _findings("\n".join(lines) + "\n") == []


def test_a_counted_fact_is_not_a_judgement() -> None:
    src = "def test_envelopes() -> None:\n    assert len(sent) == 3\n    assert rounds == 2\n"
    assert _findings(src) == []


# meiva:note
# The baseline is what keeps the gate off every pre-existing site: the same comparison keyed
# under its file and function stops being reported, while a second one in that function does not.
def test_a_baseline_entry_silences_its_own_site_only() -> None:
    key = ("tests/test_probe.py", "test_reports_progress", "elapsed < N")
    assert _rule.findings_in_source(_NEW_SITE, key[0], baseline=frozenset({key})) == []
    added = _NEW_SITE.replace(
        "    assert elapsed < 0.5\n", "    assert elapsed < 0.5\n    assert elapsed > 0.25\n"
    )
    assert len(_rule.findings_in_source(added, key[0], baseline=frozenset({key}))) == 1


# meiva:note
# The gate, end to end on a throwaway repo: a test file with the new assertion reds the run, the
# same file with the marker passes it, and the baseline is what a `--write-baseline` run records.
def _repo(tmp_path: Path, source: str) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_probe.py").write_text(source, encoding="utf-8")
    return tmp_path


def test_the_gate_turns_red_on_a_new_site_and_green_with_the_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, _NEW_SITE)
    assert _lint.main([], repo_root=root) == 1
    assert "tests/test_probe.py:7: error:" in capsys.readouterr().out
    (root / "tests" / "test_probe.py").write_text(
        _NEW_SITE.replace(
            "assert elapsed < 0.5", "assert elapsed < 0.5  # timing-guard: only catches a hang"
        ),
        encoding="utf-8",
    )
    assert _lint.main([], repo_root=root) == 0


def test_a_missing_target_path_is_an_error(tmp_path: Path) -> None:
    root = _repo(tmp_path, _NEW_SITE)
    assert _lint.main(["tests/absent.py"], repo_root=root) == 1
