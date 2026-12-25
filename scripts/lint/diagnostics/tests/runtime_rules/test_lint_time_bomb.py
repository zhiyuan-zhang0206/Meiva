"""`scripts/lint/diagnostics/time_bomb.py` — the fixed-instant / real-clock test invariant.

A test that asserts an exact equality on a value derived from a repo fixed
instant while the derivation can reach the real clock is correct only while
the wall clock keeps a particular relation to the constant — a relation that
expires (two such tests went deterministic red within seven days,
each ejecting the merge-queue batch). The lint has two halves:

- source: a function that accepts a clock parameter must thread it into the
  fixed-instant window boundary instead of letting the callee fall back to
  the real clock (the rollup bomb: `compute_rollup(now_utc=...)`
  reaching the label-window split without `now=`; that seam has since been
  removed);
- test: exact `==` on a fixed-instant-derived expression inside a function
  whose derivation reaches an unpinned real-now path (the inspect bomb:
  `client.get(...)` + `== INDEX_LABEL_CUTOVER_AT`), and a fixed calendar
  literal bound to a window-shaped name (the fixture-date red).

The known bombs are reproduced as regression fixtures.
"""

from __future__ import annotations

import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.lint.diagnostics import time_bomb
from scripts.rules.meizel_adapter import framework_dirs, roles_at

_REPO_ROOT = Path(__file__).resolve().parents[5]
_FRAMEWORK_DIRS = framework_dirs(roles_at(_REPO_ROOT))

_Scratch = tuple[Path, Callable[[list[Path]], list[str]]]


@pytest.fixture()
def scratch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> _Scratch:
    """Run the public lint against a synthetic repo and collect its diagnostics."""
    for directory in (*_FRAMEWORK_DIRS, "packaging", "scripts", "tests"):
        (tmp_path / directory).mkdir()

    def scan(paths: list[Path]) -> list[str]:
        result = time_bomb.main([str(path) for path in paths], repo_root=tmp_path)
        output = capsys.readouterr()
        errors = output.err.splitlines()
        assert output.out == ""
        assert result == (1 if errors else 0)
        return errors

    return tmp_path, scan


FIXED_FAMILY = """
from datetime import UTC, datetime, timedelta

INDEX_LABEL_CUTOVER_AT = datetime(2026, 8, 23, 11, 0, tzinfo=UTC)
LEGACY_READ_EXPIRES_AT = INDEX_LABEL_CUTOVER_AT + timedelta(hours=168, minutes=10)


def retention_floor(now: datetime | None = None) -> datetime:
    return (now if now is not None else datetime.now(UTC)) - timedelta(hours=168)


def split_index_label_window(start: datetime, end: datetime, now: datetime | None = None):
    current = now if now is not None else datetime.now(UTC)
    return ("legacy", "indexed") if current < LEGACY_READ_EXPIRES_AT else ("indexed",)
"""


def _write(root: Path, rel: str, body: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return p


# ── rule 1: source clock threading into the fixed-instant world ────────────


def test_unthreaded_split_inside_clocked_function_is_rejected(scratch: _Scratch) -> None:
    root, scan = scratch
    _write(root, "base/lint_fixture/fixed_window.py", FIXED_FAMILY)
    _write(
        root,
        "meiva_meta_harness/events_maintenance.py",
        """
        from base.lint_fixture.fixed_window import split_index_label_window


        def compute_rollup(*, now_utc):
            day = now_utc.date()
            return _aggregate(day)


        def _aggregate(day):
            return split_index_label_window(day, day)
        """,
    )
    errors = scan([root / "meiva_meta_harness"])
    assert len(errors) == 1
    assert "compute_rollup" in errors[0]
    assert "now_utc" in errors[0]
    assert "_aggregate" in errors[0]


def test_threaded_split_is_allowed(scratch: _Scratch) -> None:
    root, scan = scratch
    _write(root, "base/lint_fixture/fixed_window.py", FIXED_FAMILY)
    _write(
        root,
        "meiva_meta_harness/events_maintenance.py",
        """
        from base.lint_fixture.fixed_window import split_index_label_window


        def compute_rollup(*, now_utc):
            now = now_utc
            return _aggregate(now)


        def _aggregate(now):
            return split_index_label_window(now, now, now=now)
        """,
    )
    errors = scan([root / "meiva_meta_harness"])
    assert errors == []


# ── rule 2: test-side exact equality on an unpinned fixed instant ──────────


def test_inspect_bomb_exact_equality_after_opaque_http_is_rejected(scratch: _Scratch) -> None:
    """Regression: the agent-inspect bomb — `client.get(...)` then
    `assert ... == INDEX_LABEL_CUTOVER_AT`."""
    root, scan = scratch
    _write(root, "base/lint_fixture/fixed_window.py", FIXED_FAMILY)
    _write(
        root,
        "tests/test_inspect.py",
        """
        from base.lint_fixture.fixed_window import INDEX_LABEL_CUTOVER_AT, retention_floor


        class _Client:
            def get(self, url):
                return {"from_": retention_floor()}


        def test_inspect_uses_indexed_window():
            client = _Client()
            lifecycle = client.get("/inspect")
            assert lifecycle["from_"] == INDEX_LABEL_CUTOVER_AT
        """,
    )
    errors = scan([root / "tests"])
    assert len(errors) == 1
    assert "test_inspect.py:" in errors[0]
    assert "time-bomb test" in errors[0]
    assert "opaque HTTP" in errors[0]


def test_rollup_bomb_unpinned_callee_derivation_is_rejected(scratch: _Scratch) -> None:
    """Regression: the rollup bomb — the test pins `now_utc` but the
    production clock is unthreaded, so the exact aggregate still rides the
    wall clock."""
    root, scan = scratch
    _write(root, "base/lint_fixture/fixed_window.py", FIXED_FAMILY)
    _write(
        root,
        "meiva_meta_harness/events_maintenance.py",
        """
        from base.lint_fixture.fixed_window import split_index_label_window


        def compute_rollup(*, now_utc):
            return _aggregate(now_utc.date())


        def _aggregate(day):
            return split_index_label_window(day, day)
        """,
    )
    _write(
        root,
        "tests/test_rollup.py",
        """
        from base.lint_fixture.fixed_window import INDEX_LABEL_CUTOVER_AT

        from meiva_meta_harness.events_maintenance import compute_rollup


        def test_nonzero_rewrites_day():
            day = INDEX_LABEL_CUTOVER_AT.date()
            result = compute_rollup(db, now_utc=INDEX_LABEL_CUTOVER_AT)
            assert result == (day, day, 1, 1)
        """,
    )
    errors = scan([root / "tests"])
    assert len(errors) == 1
    assert "clock not pinned" in errors[0]


def test_pinned_clock_exact_equality_is_allowed(scratch: _Scratch) -> None:
    """The fleet-graph shape: the call site passes a fixed-derived `now`, so
    `== INDEX_LABEL_CUTOVER_AT` is deterministic forever."""
    root, scan = scratch
    _write(root, "base/lint_fixture/fixed_window.py", FIXED_FAMILY)
    _write(
        root,
        "gateway/routers/fleet/fleet_graph.py",
        """
        from base.lint_fixture.fixed_window import INDEX_LABEL_CUTOVER_AT


        def fetch_edges(*, now):
            return {"to": min(INDEX_LABEL_CUTOVER_AT, now)}
        """,
    )
    _write(
        root,
        "tests/test_fleet.py",
        """
        from datetime import timedelta

        from gateway.routers.fleet.fleet_graph import fetch_edges
        from base.lint_fixture.fixed_window import INDEX_LABEL_CUTOVER_AT


        def test_edge_tail_is_scoped():
            now = INDEX_LABEL_CUTOVER_AT + timedelta(days=1)
            calls = fetch_edges(now=now)
            assert calls["to"] == INDEX_LABEL_CUTOVER_AT
        """,
    )
    errors = scan([root / "tests"])
    assert errors == []


def test_opt_out_comment_suppresses(scratch: _Scratch) -> None:
    root, scan = scratch
    _write(root, "base/lint_fixture/fixed_window.py", FIXED_FAMILY)
    _write(
        root,
        "tests/test_inspect.py",
        """
        from base.lint_fixture.fixed_window import INDEX_LABEL_CUTOVER_AT, retention_floor


        class _Client:
            def get(self, url):
                return {"from_": retention_floor()}


        def test_acknowledged():
            client = _Client()
            lifecycle = client.get("/inspect")
            assert lifecycle["from_"] == INDEX_LABEL_CUTOVER_AT  # time-bomb-ok: endpoint pins the constant by definition
        """,
    )
    errors = scan([root / "tests"])
    assert errors == []


# ── rule 3: fixed calendar fixtures bound to window-shaped names ────────────


def test_fixture_date_dict_value_is_rejected(scratch: _Scratch) -> None:
    """Regression: the queue-level red — a fixed date pinned as the
    `day` window input rotted once the real clock rolled past it."""
    root, scan = scratch
    _write(
        root,
        "tests/test_daily_report.py",
        """
        def test_report_day():
            payload = {"day": "2026-09-06", "rows": 3}
        """,
    )
    errors = scan([root / "tests"])
    assert len(errors) == 1
    assert "tests/test_daily_report.py:" in errors[0]
    assert "time-bomb fixture date" in errors[0]
    assert "'day'" in errors[0]


def test_clock_derived_window_values_are_allowed(scratch: _Scratch) -> None:
    root, scan = scratch
    _write(
        root,
        "tests/test_daily_report.py",
        """
        from datetime import timedelta


        def test_report_day(now):
            since = now - timedelta(days=7)
            payload = {"day": day.isoformat(), "since": since}
        """,
    )
    errors = scan([root / "tests"])
    assert errors == []


def test_explicit_missing_target_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A typo'd explicit path must fail the gate, not pass as a silent empty scan."""
    good = tmp_path / "ok.py"
    good.write_text("value = 1\n", encoding="utf-8")
    missing = tmp_path / "typo.py"
    assert time_bomb.main([str(missing)], repo_root=tmp_path) == 1
    assert str(missing) in capsys.readouterr().err
    assert time_bomb.main([str(good), str(missing)], repo_root=tmp_path) == 1
    assert time_bomb.main(["typo-missing.py"], repo_root=tmp_path) == 1


def test_changed_test_keeps_repository_callee_analysis(
    scratch: _Scratch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _ = scratch
    _write(root, "base/lint_fixture/fixed_window.py", FIXED_FAMILY)
    _write(
        root,
        "meiva_meta_harness/window.py",
        """
        from base.lint_fixture.fixed_window import retention_floor

        def plan(now):
            return retention_floor()
        """,
    )
    _write(
        root,
        "tests/test_window.py",
        """
        from base.lint_fixture.fixed_window import INDEX_LABEL_CUTOVER_AT
        from meiva_meta_harness.window import plan

        def test_window():
            result = plan(now=INDEX_LABEL_CUTOVER_AT)
            assert result == INDEX_LABEL_CUTOVER_AT
        """,
    )
    assert time_bomb.main(["--only", "tests/test_window.py"], repo_root=root) == 1
    errors = capsys.readouterr().err.splitlines()
    assert len(errors) == 1
    assert "tests/test_window.py:" in errors[0]
    assert "clock not pinned" in errors[0]
    assert time_bomb.main(["--only"], repo_root=root) == 0
    assert capsys.readouterr().err == ""
