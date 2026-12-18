"""Contract tests for the conservative PR backend test selector.

Each test runs the selector against a miniature checkout so import discovery,
changed-file handling, and timing estimates remain independent of this repo's
current source tree. The per-path owner rules and the tracked-tree completeness
guard live in test_test_selector_owner_rules.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from time import perf_counter

import pytest
from meizel.api import roles_at
from pydantic import BaseModel, TypeAdapter

from scripts.ci import shard_counts, test_impact, test_selector
from scripts.ci.test_impact import python_files


class _SelectorOutput(BaseModel):
    decision: str
    mode: str
    tests: list[str]
    map_source_count: int


_REPO_ROOT = Path(__file__).resolve().parents[2]

ROLES = roles_at(_REPO_ROOT)
_ESTIMATE_CHILD = Path(__file__).with_name("child_estimate_seconds.py")


def test_a_batch_without_its_member_list_keeps_the_full_suite(tmp_path: Path) -> None:
    # meiva:note
    # A batch whose members this run cannot read keeps the full net, and so does a non-PR event.
    repo_root = _selector_repo(tmp_path)
    result = test_selector.select_tests(
        ["cli/commands.py"],
        repo_root=repo_root,
        event="pull_request",
        head_ref="trunk-merge/batch-42",
    )

    assert (result.decision, result.reason) == ("FULL", "queue-members-unknown")

    push_result = test_selector.select_tests(["cli/commands.py"], repo_root=tmp_path, event="push")

    assert (push_result.decision, push_result.reason) == ("FULL", "non-pr-event")


def test_a_batch_that_names_members_but_changes_nothing_keeps_the_full_suite(
    tmp_path: Path,
) -> None:
    # meiva:note
    # The one contradiction the selector can see without a member's own diff: a body that names
    # members and a changed list that is empty cannot both be true.
    repo_root = _selector_repo(tmp_path)
    result = test_selector.select_tests(
        [],
        repo_root=repo_root,
        event="pull_request",
        head_ref="trunk-merge/batch-42",
        members=(7603, 7610),
    )

    assert (result.decision, result.reason) == ("FULL", "queue-members-no-changes")


def test_a_batch_with_its_members_selects_what_the_union_of_them_selects(tmp_path: Path) -> None:
    # meiva:note
    # The batch's changed list is already its members' union; the ordinary rules measure it.
    repo_root = _selector_repo(tmp_path)
    batch = test_selector.select_tests(
        ["cli/commands.py"],
        repo_root=repo_root,
        event="pull_request",
        head_ref="trunk-merge/batch-42",
        members=(7603,),
    )
    alone = test_selector.select_tests(["cli/commands.py"], repo_root=repo_root)

    assert batch.decision == "SELECTED"
    assert (batch.decision, batch.tests) == (alone.decision, alone.tests)


def test_a_batch_that_changes_both_sides_keeps_the_full_suite(tmp_path: Path) -> None:
    # meiva:note
    # A frontend and a backend path in one batch meet in a contract no owner rule crosses.
    repo_root = _selector_repo(tmp_path)
    _write(repo_root, "ui/web/src/App.tsx", "export const app = 1;\n")

    result = test_selector.select_tests(
        ["cli/commands.py", "ui/web/src/App.tsx"],
        repo_root=repo_root,
        event="pull_request",
        head_ref="trunk-merge/batch-42",
        members=(7603, 7610),
    )

    assert (result.decision, result.reason) == ("FULL", "cross-domain-batch")
    assert "frontend ui/web/src/App.tsx" in " ".join(result.diagnostics)


def _write(repo_root: Path, relative_path: str, content: str = "") -> None:
    path = repo_root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _selector_repo(tmp_path: Path) -> Path:
    """Build a small checkout with direct imports and known test timings."""
    _write(
        tmp_path,
        "pyproject.toml",
        "[tool.pytest.ini_options]\n"
        'testpaths = ["tests", "base/**/tests", "cli/**/tests", "scripts/**/tests"]\n',
    )
    files = {
        "agent/execution/child.py": "",
        "cli/commands.py": "",
        "ops/worker.py": "",
        "scripts/only_helper.py": "",
        "base/lm/__init__.py": "",
        "tests/unit/conftest.py": "",
        "tests/unit/helper.py": "from scripts import only_helper\n",
        "tests/unit/test_changed.py": "def test_changed(): pass\n",
        "tests/unit/test_imports.py": (
            "import cli.commands\n"
            "from ops import worker\n"
            "\n"
            "def test_imports(): pass\n"
            "\n"
            "def lazy_imports():\n"
            "    from agent.execution import child as exec_child\n"
            "    from base import lm\n"
        ),
        "tests/unit/test_other.py": "def test_other(): pass\n",
        "tests/e2e/test_browser.py": "import cli.commands\n",
        # The test the cli package owns: a changed cli source reaches it.
        "cli/tests/test_owner.py": "def test_owner(): pass\n",
    }
    for relative_path, content in files.items():
        _write(tmp_path, relative_path, content)
    _write(
        tmp_path,
        ".test_durations",
        json.dumps(
            {
                "tests/e2e/test_browser.py::test_browser": 100.0,
                "tests/unit/test_changed.py::test_changed": 2.0,
                "tests/unit/test_imports.py::test_imports": 3.0,
                "tests/unit/test_other.py::test_other": 5.0,
                "cli/tests/test_owner.py::test_owner": 1.0,
            }
        ),
    )
    return tmp_path


def test_builds_a_direct_import_reverse_map_from_every_test_scope(tmp_path: Path) -> None:
    """Removing a lazy import must remove its importer from the source map."""
    repo_root = _selector_repo(tmp_path)

    reverse_map = test_selector.build_import_reverse_map(repo_root)

    expected_importer = {"tests/unit/test_imports.py"}
    assert reverse_map["agent/execution/child.py"] == expected_importer
    assert reverse_map["cli/commands.py"] == expected_importer
    assert reverse_map["ops/worker.py"] == expected_importer
    assert reverse_map["base/lm/__init__.py"] == expected_importer
    assert "scripts/only_helper.py" not in reverse_map


def test_selects_mapped_sources_and_changed_tests_in_sorted_order(tmp_path: Path) -> None:
    """A reversed diff must still run its direct tests plus its new test file."""
    repo_root = _selector_repo(tmp_path)

    result = test_selector.select_tests(
        ["tests/unit/test_changed.py", "cli/commands.py"], repo_root=repo_root
    )

    assert result.decision == "SELECTED"
    assert result.reason == "owner-tests"
    assert result.tests == (
        "cli/tests/test_owner.py",
        "tests/unit/test_changed.py",
        "tests/unit/test_imports.py",
    )
    assert result.count == 3
    assert result.est_seconds == 6.0
    assert result.full_est_seconds == 11.0


def test_tree_scan_tests_join_every_selected_subset(tmp_path: Path) -> None:
    """A repo-wide scan test must run in every SELECTED subset, not only when a
    changed source happens to import it (task #4183: the #3020 false green)."""
    repo_root = _selector_repo(tmp_path)
    _write(repo_root, "tests/unit/test_lint_demo.py", "def test_demo(): pass\n")
    _write(repo_root, "tests/unit/test_filler.py", "def test_filler(): pass\n")
    _write(
        repo_root,
        ".test_durations",
        json.dumps(
            {
                "tests/unit/test_changed.py::test_changed": 2.0,
                "tests/unit/test_imports.py::test_imports": 3.0,
                "tests/unit/test_other.py::test_other": 5.0,
                "tests/unit/test_filler.py::test_filler": 60.0,
            }
        ),
    )

    result = test_selector.select_tests(["cli/commands.py"], repo_root=repo_root)

    assert result.decision == "SELECTED"
    assert result.tests == (
        "cli/tests/test_owner.py",
        "tests/unit/test_imports.py",
        "tests/unit/test_lint_demo.py",
    )


# meiva:note
# A test that pins a whole-repository table to the tracked files can be broken by a call site in any
# file, which no import reaches: it is marked `registry` and always selected.
def test_a_registry_test_joins_every_selected_subset(tmp_path: Path) -> None:
    repo_root = _selector_repo(tmp_path)
    _write(
        repo_root,
        "tests/unit/test_callers.py",
        "import pytest\n\npytestmark = pytest.mark.registry\n\n\ndef test_callers(): pass\n",
    )
    _write(repo_root, "tests/unit/test_filler.py", "def test_filler(): pass\n")
    _write(
        repo_root,
        ".test_durations",
        json.dumps(
            {
                "tests/unit/test_imports.py::test_imports": 3.0,
                "tests/unit/test_other.py::test_other": 5.0,
                "tests/unit/test_filler.py::test_filler": 60.0,
            }
        ),
    )

    result = test_selector.select_tests(["cli/commands.py"], repo_root=repo_root)

    assert result.decision == "SELECTED"
    assert "tests/unit/test_callers.py" in result.tests
    assert "tests/unit/test_filler.py" not in result.tests


@pytest.mark.parametrize(
    ("changed_path", "reason"),
    [
        ("pyproject.toml", "global-path:pyproject.toml"),
        ("conftest.py", "global-path:conftest.py"),
        ("tests/fixtures/env.py", "global-path:tests/fixtures/env.py"),
        ("db/schema.sql", "global-path:db/schema.sql"),
        ("migrations/0001_init.sql", "global-path:migrations/0001_init.sql"),
        ("mystery/thing.py", "unmapped"),
    ],
)
def test_forces_full_for_unsafe_paths(tmp_path: Path, changed_path: str, reason: str) -> None:
    """Removing a conservative escape hatch must leave an unsafe subset behind."""
    repo_root = _selector_repo(tmp_path)
    if not (repo_root / changed_path).exists():
        _write(repo_root, changed_path)

    result = test_selector.select_tests([changed_path], repo_root=repo_root)

    assert result.decision == "FULL"
    assert result.reason == reason


def test_docs_only_skips_but_schedule_docs_stay_conservative(tmp_path: Path) -> None:
    """A schedule document is operational input, not a harmless docs-only change."""
    repo_root = _selector_repo(tmp_path)
    _write(repo_root, "schedules/guide.md")

    docs = test_selector.select_tests(["docs/conventions/guide.md"], repo_root=repo_root)
    schedule_doc = test_selector.select_tests(["schedules/guide.md"], repo_root=repo_root)

    assert docs.decision == "SKIP"
    assert schedule_doc.decision != "SKIP"
    checkout = test_selector.load_checkout(repo_root)
    assert (
        test_selector.classify_path("schedules/guide.md", checkout)
        is test_selector.PathClass.PACKAGE
    )


@pytest.mark.parametrize(
    ("timings", "estimate", "full_estimate"),
    [
        pytest.param(
            {
                "tests/unit/test_changed.py::test_changed": 0.5,
                "tests/unit/test_imports.py::test_imports": 9.0,
                "tests/unit/test_other.py::test_other": 0.5,
                "cli/tests/test_owner.py::test_owner": 0.5,
            },
            9.5,
            10.5,
            id="above-80-percent-of-the-full-estimate",
        ),
        pytest.param(
            {
                "tests/unit/test_changed.py::test_changed": 5000.0,
                "tests/unit/test_imports.py::test_imports": 1000.0,
                "tests/unit/test_other.py::test_other": 1000.0,
                "cli/tests/test_owner.py::test_owner": 7000.0,
            },
            8000.0,
            14000.0,
            id="over-half-of-a-suite-larger-than-the-subset-job",
        ),
    ],
)
def test_a_large_subset_is_still_selected_because_the_queue_is_the_backstop(
    tmp_path: Path, timings: dict[str, float], estimate: float, full_estimate: float
) -> None:
    repo_root = _selector_repo(tmp_path)
    _write(repo_root, ".test_durations", json.dumps(timings))

    result = test_selector.select_tests(["cli/commands.py"], repo_root=repo_root)

    assert (result.decision, result.reason) == ("SELECTED", "owner-tests")
    assert result.tests == ("cli/tests/test_owner.py", "tests/unit/test_imports.py")
    assert (result.est_seconds, result.full_est_seconds) == (estimate, full_estimate)


@pytest.mark.parametrize(
    ("tests", "estimate", "full_estimate", "collectable", "shards"),
    [
        pytest.param(40, 10.0, 1000.0, 100, 1, id="small-subset-is-one-shard"),
        pytest.param(40, 125.0, 1000.0, 100, 1, id="exactly-one-full-shard-is-one-shard"),
        pytest.param(40, 126.0, 1000.0, 100, 2, id="just-over-one-full-shard-is-two"),
        pytest.param(40, 500.0, 1000.0, 100, 4, id="half-the-suite-is-half-the-fanout"),
        pytest.param(100, 1000.0, 1000.0, 100, 8, id="the-whole-suite-is-the-whole-fanout"),
        pytest.param(40, 1500.0, 1000.0, 100, 8, id="never-wider-than-the-fanout"),
        pytest.param(50, 0.0, 0.0, 100, 4, id="no-timings-count-files"),
        pytest.param(3, 900.0, 1000.0, 100, 3, id="never-more-shards-than-files"),
        pytest.param(0, 0.0, 0.0, 100, 1, id="nothing-selected-is-one-shard"),
    ],
)
def test_a_subset_runs_on_its_share_of_the_full_fanout(
    tests: int, estimate: float, full_estimate: float, collectable: int, shards: int
) -> None:
    assert shard_counts.FULL_FANOUT_SHARDS == 8
    assert shard_counts.subset_shard_count(tests, estimate, full_estimate, collectable) == shards


def test_only_a_selected_subset_has_shards(tmp_path: Path) -> None:
    repo_root = _selector_repo(tmp_path)

    selected = test_selector.select_tests(["cli/commands.py"], repo_root=repo_root)
    full = test_selector.select_tests(["pyproject.toml"], repo_root=repo_root)
    skipped = test_selector.select_tests(["docs/conventions/guide.md"], repo_root=repo_root)

    assert selected.decision == "SELECTED"
    assert 1 <= selected.shards <= selected.count
    assert selected.as_json()["shards"] == selected.shards
    assert (full.decision, full.shards) == ("FULL", 0)
    assert (skipped.decision, skipped.shards) == ("SKIP", 0)


def test_uses_average_duration_for_a_new_test_without_a_timing_entry(tmp_path: Path) -> None:
    """A missing timing must cost the known average instead of being free."""
    repo_root = _selector_repo(tmp_path)
    _write(repo_root, "tests/unit/test_new.py", "def test_new(): pass\n")

    result = test_selector.select_tests(["tests/unit/test_new.py"], repo_root=repo_root)

    assert result.decision == "SELECTED"
    assert result.tests == ("tests/unit/test_new.py",)
    assert abs(result.est_seconds - 11 / 4) < 1e-9
    assert abs(result.full_est_seconds - 55 / 4) < 1e-9


def test_measured_fast_files_keep_their_cost_instead_of_the_unknown_average(tmp_path: Path) -> None:
    repo_root = _selector_repo(tmp_path)
    _write(repo_root, "tests/unit/test_fast.py", "def test_fast(): pass\n")
    _write(repo_root, "tests/unit/test_zero.py", "def test_zero(): pass\n")
    timings = TypeAdapter(dict[str, float]).validate_json(
        (repo_root / ".test_durations").read_text()
    )
    timings.update(
        {
            "tests/unit/test_fast.py::test_fast": 0.019,
            "tests/unit/test_zero.py::test_zero": 0.0,
        }
    )
    _write(repo_root, ".test_durations", json.dumps(timings))

    result = test_selector.select_tests(
        ["tests/unit/test_fast.py", "tests/unit/test_zero.py"], repo_root=repo_root
    )

    assert result.decision == "SELECTED"
    assert result.est_seconds == 0.019
    assert result.full_est_seconds == 11.019


def test_uses_the_average_timing_entry_for_an_unmeasured_test_file(tmp_path: Path) -> None:
    """A multi-test known file must not inflate the cost of one new file."""
    repo_root = _selector_repo(tmp_path)
    _write(repo_root, "tests/unit/test_new.py", "def test_new(): pass\n")
    _write(
        repo_root,
        ".test_durations",
        json.dumps(
            {
                "tests/unit/test_changed.py::test_changed": 2.0,
                "tests/unit/test_imports.py::test_fast": 1.0,
                "tests/unit/test_imports.py::test_slow": 2.0,
                "tests/unit/test_other.py::test_other": 5.0,
            }
        ),
    )

    result = test_selector.select_tests(["tests/unit/test_new.py"], repo_root=repo_root)

    assert result.est_seconds == 2.5
    assert result.full_est_seconds == 15.0


def test_json_cli_output_is_machine_readable_and_deterministic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Changing input order must not make the CI audit trail unstable."""
    repo_root = _selector_repo(tmp_path)
    changed_files = repo_root / "changed.txt"
    changed_files.write_text("tests/unit/test_changed.py\ncli/commands.py\n")

    assert (
        test_selector.main(
            [
                "--changed-files",
                str(changed_files),
                "--repo-root",
                str(repo_root),
                "--json",
            ]
        )
        == 0
    )
    printed = capsys.readouterr().out
    payload = _SelectorOutput.model_validate_json(printed)

    assert payload.decision == "SELECTED"
    assert payload.mode == "enforce"  # ci.yml default when the env is unset
    assert payload.tests == [
        "cli/tests/test_owner.py",
        "tests/unit/test_changed.py",
        "tests/unit/test_imports.py",
    ]
    assert payload.map_source_count >= 4

    repeated = test_selector.select_tests(
        ["cli/commands.py", "tests/unit/test_changed.py"], repo_root=repo_root
    )
    assert repeated.as_json() == TypeAdapter(dict[str, object]).validate_json(printed)


def test_selector_mode_is_audit_metadata_from_the_workflow_env() -> None:
    """The recorded mode follows ci.yml's switch; the default matches it."""
    assert test_selector.selection_mode({}) == "enforce"
    assert test_selector.selection_mode({"TEST_SELECTION_MODE": "shadow"}) == "shadow"


def test_duration_estimates_are_identical_across_python_hash_seeds() -> None:
    """Hash-randomized set iteration must not change the audit JSON."""
    outputs: list[str] = []
    for seed in ("1", "2", "3"):
        environment = os.environ | {"PYTHONHASHSEED": seed}
        completed = subprocess.run(  # noqa: S603 -- fixed interpreter and in-repo helper
            [sys.executable, str(_ESTIMATE_CHILD)],
            cwd=_REPO_ROOT,
            capture_output=True,
            check=True,
            env=environment,
            text=True,
        )
        out = completed.stdout or ""
        outputs.append(out)

    assert len(set(outputs)) == 1


# meiva:note
# The production checkout's selector map is guarded by two counted facts, never by a clock.
# Coverage: the inputs the map answers with must cover the tree the static pass walks
# (`map_source_count >= 0.9 * python_files`, 1.013 today), so a map that answers with a
# handful of files, or that dropped a package inside the walk, is red where it used to be
# silently blind. Fineness: one leaf source must select a small share of the collectable
# suite (96 of 2355 today), which is the only fact that catches a map where every source
# reaches every test — that keeps `map_source_count` large while making every selection
# suite-sized. A code top removed from the walk itself shrinks both sides of the ratio;
# the miniature-repo tests and `test_every_tracked_path_has_an_owner` own that boundary.
#
# `elapsed` below is a hang backstop, not a performance criterion: the same code measured
# 42.8 s at load 26.2 and 177.6 s at load 30.9 on one machine, so a 60 s budget measured
# the runner. 600 s is 10x the 47-63 s a loaded runner took and only catches a wedge.
def test_real_repository_map_covers_the_tree_and_stays_fine_grained(tmp_path: Path) -> None:
    # meiva:note
    # S603 is answered by the fixture: a fixed `sys.executable` runs in-repo code
    # (`-m scripts.ci.test_selector`), never a shell or a caller-supplied path. The child is
    # the point — the classify job runs the selector with no tracer, and the repository does
    # not enable coverage's subprocess measurement, so this measurement matches production.
    changed_files = tmp_path / "changed.txt"
    changed_files.write_text("scripts/ci/test_selector.py\n")
    started = perf_counter()
    completed = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "scripts.ci.test_selector",
            "--changed-files",
            str(changed_files),
            "--repo-root",
            str(_REPO_ROOT),
            "--json",
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        check=True,
        text=True,
    )
    elapsed = perf_counter() - started
    payload = _SelectorOutput.model_validate_json(completed.stdout)

    tracked_sources = sum(1 for _ in python_files(_REPO_ROOT))
    assert tracked_sources > 0
    assert payload.map_source_count >= 0.9 * tracked_sources, (
        f"the map covers {payload.map_source_count} inputs for {tracked_sources} tracked "
        "Python files: a code top or a package dropped out of the static pass"
    )

    collectable = len(test_selector.load_checkout(_REPO_ROOT).collectable)
    selected = payload.tests
    assert payload.decision == "SELECTED"
    assert 0 < len(selected) < 0.2 * collectable, (
        f"one leaf source selected {len(selected)} of {collectable} tests: the map is not "
        "fine-grained"
    )
    # meiva:note
    # Hang backstop only, not a criterion. Re-adding a wall-clock budget means deleting this
    # note and the one above the function first.
    assert elapsed < 600


def test_cli_reports_an_unreadable_changed_file_as_an_invocation_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An absent changed-file input must use argparse's documented exit code."""
    with pytest.raises(SystemExit) as error:
        test_selector.main(["--changed-files", str(tmp_path / "missing.txt")])

    assert error.value.code == 2
    assert "cannot read changed files" in capsys.readouterr().err


# ── tests that live inside a package (`<pkg>/**/tests/`) ────────────────────
#
# A test sits either in the top-level tests/ or beside the code it proves. The
# selector must treat both alike, or a test moving into its package silently
# leaves its universe (and a test-only edit there forces the full suite).


def _package_tests_repo(tmp_path: Path) -> Path:
    repo_root = _selector_repo(tmp_path)
    _write(repo_root, "base/lm/tests/test_lm.py", "from base import lm\n\ndef test_lm(): pass\n")
    _write(repo_root, "base/lm/tests/helper.py", "VALUE = 1\n")
    _write(repo_root, "base/lm/tests/conftest.py", "")
    _write(
        repo_root,
        "cli/tests/test_cli.py",
        "from base.lm.tests import helper\n\ndef test_cli(): pass\n",
    )
    _write(repo_root, "scripts/tests/test_script.py", "def test_script(): pass\n")
    # Production modules that merely carry a test_ prefix are not tests.
    _write(repo_root, "base/db/test_db_guard.py", "def assert_test_db_url(): pass\n")
    _write(repo_root, "scripts/ci/test_selector.py", "")
    return repo_root


def test_package_tests_directories_are_in_the_collectable_universe(tmp_path: Path) -> None:
    repo_root = _package_tests_repo(tmp_path)

    assert test_selector.collectable_test_paths(repo_root) == {
        "tests/unit/test_changed.py",
        "tests/unit/test_imports.py",
        "tests/unit/test_other.py",
        "base/lm/tests/test_lm.py",
        "cli/tests/test_cli.py",
        "scripts/tests/test_script.py",
        "cli/tests/test_owner.py",
    }


def test_reverse_map_reads_the_tests_inside_packages(tmp_path: Path) -> None:
    repo_root = _package_tests_repo(tmp_path)

    reverse_map = test_selector.build_import_reverse_map(repo_root)

    assert reverse_map["base/lm/__init__.py"] == {
        "tests/unit/test_imports.py",
        "base/lm/tests/test_lm.py",
        "cli/tests/test_cli.py",
    }
    # A helper beside the tests is a source key like any module.
    assert reverse_map["base/lm/tests/helper.py"] == {"cli/tests/test_cli.py"}


def test_a_test_only_edit_inside_a_package_selects_just_that_test(tmp_path: Path) -> None:
    repo_root = _package_tests_repo(tmp_path)

    result = test_selector.select_tests(["base/lm/tests/test_lm.py"], repo_root=repo_root)

    assert result.decision == "SELECTED"
    assert result.tests == ("base/lm/tests/test_lm.py",)
    assert result.forced_roots == ()


def test_a_source_edit_under_base_runs_its_importers_and_its_package_tests(
    tmp_path: Path,
) -> None:
    """`base/` is no longer a forced root: the owner rules decide."""
    repo_root = _package_tests_repo(tmp_path)

    result = test_selector.select_tests(["base/lm/__init__.py"], repo_root=repo_root)

    assert (result.decision, result.reason) == ("SELECTED", "owner-tests")
    assert result.tests == (
        "base/lm/tests/test_lm.py",
        "cli/tests/test_cli.py",
        "tests/unit/test_imports.py",
    )


def test_a_helper_edit_inside_a_package_reaches_its_importers(tmp_path: Path) -> None:
    repo_root = _package_tests_repo(tmp_path)

    result = test_selector.select_tests(["base/lm/tests/helper.py"], repo_root=repo_root)

    assert result.decision == "SELECTED"
    assert result.tests == ("base/lm/tests/test_lm.py", "cli/tests/test_cli.py")


def test_a_conftest_inside_a_package_selects_only_that_package_tests(tmp_path: Path) -> None:
    repo_root = _package_tests_repo(tmp_path)

    result = test_selector.select_tests(["base/lm/tests/conftest.py"], repo_root=repo_root)

    assert (result.decision, result.tests) == ("SELECTED", ("base/lm/tests/test_lm.py",))


def test_markdown_inside_a_package_tests_directory_is_not_documentation(tmp_path: Path) -> None:
    """A data file beside the tests is a test input: it runs that package's tests."""
    repo_root = _package_tests_repo(tmp_path)
    _write(repo_root, "base/lm/tests/expected.md", "expected output\n")

    result = test_selector.select_tests(["base/lm/tests/expected.md"], repo_root=repo_root)

    assert (result.decision, result.tests) == ("SELECTED", ("base/lm/tests/test_lm.py",))


def test_a_production_module_named_test_is_not_a_test(tmp_path: Path) -> None:
    repo_root = _package_tests_repo(tmp_path)

    result = test_selector.select_tests(["scripts/ci/test_selector.py"], repo_root=repo_root)

    assert result.tests == ("scripts/tests/test_script.py",)
    assert result.decision == "SELECTED"


def test_a_package_test_without_a_timing_entry_costs_the_average(tmp_path: Path) -> None:
    """A moved test has no `.test_durations` id until the nightly refresh: it costs the
    average of the known tests, never nothing and never an error."""
    repo_root = _package_tests_repo(tmp_path)

    result = test_selector.select_tests(["scripts/tests/test_script.py"], repo_root=repo_root)

    assert result.decision == "SELECTED"
    assert result.tests == ("scripts/tests/test_script.py",)
    assert abs(result.est_seconds - 11 / 4) < 1e-9


@pytest.mark.parametrize(
    "path",
    [
        "docs/contributing.md",
        "docs/conventions/testing.md",
        "docs/decisions/record.md",
        "docs/postmortems/incident.md",
    ],
)
def test_relocated_project_docs_skip_backend_tests(tmp_path: Path, path: str) -> None:
    result = test_selector.select_tests([path], repo_root=_selector_repo(tmp_path))
    assert result.decision == "SKIP"
    assert result.reason == "docs-only"


def test_component_docs_skip_only_the_regular_pr_suite(tmp_path: Path) -> None:
    _selector_repo(tmp_path)
    paths = [
        "scripts/lint/docs/lint.md",
        "base/lm/docs/lm.md",
        "ui/web/src/docs/components.md",
    ]
    result = test_selector.select_tests(paths, repo_root=tmp_path)
    assert (result.decision, result.reason) == ("SKIP", "docs-only")

    for event, head_ref, reason in [
        ("push", "", "non-pr-event"),
        ("pull_request", "trunk-merge/batch-42", "queue-members-unknown"),
    ]:
        queued = test_selector.select_tests(
            paths, repo_root=tmp_path, event=event, head_ref=head_ref
        )
        assert (queued.decision, queued.reason) == ("FULL", reason)

    batch = test_selector.select_tests(
        paths,
        repo_root=tmp_path,
        event="pull_request",
        head_ref="trunk-merge/batch-42",
        members=(7603,),
    )
    assert (batch.decision, batch.reason) == ("SKIP", "docs-only")


def test_component_docs_preserve_selection_for_other_changes(tmp_path: Path) -> None:
    repo_root = _selector_repo(tmp_path)
    docs = ["scripts/lint/docs/lint.md", "base/lm/docs/lm.md"]
    for changed_path, expected_tests in [
        ("tests/unit/test_changed.py", ("tests/unit/test_changed.py",)),
        ("cli/commands.py", ("cli/tests/test_owner.py", "tests/unit/test_imports.py")),
    ]:
        result = test_selector.select_tests([changed_path, *docs], repo_root=repo_root)
        assert (result.decision, result.tests) == ("SELECTED", expected_tests), changed_path

    source = test_selector.select_tests(["base/lm/__init__.py", *docs], repo_root=repo_root)
    alone = test_selector.select_tests(["base/lm/__init__.py"], repo_root=repo_root)
    assert (source.decision, source.tests) == (alone.decision, alone.tests)


def test_okf_test_data_and_operational_markdown_are_not_documentation(tmp_path: Path) -> None:
    """Only a component's docs layer is documentation; test data and operational
    Markdown stay code-directory files that the owner rules select tests for."""
    repo_root = _selector_repo(tmp_path)
    checkout_paths = [
        "scripts/lint/tests/docs/expected.md",
        "base/lm/tests/docs/expected.md",
        "tests/docs/expected.md",
        "schedules/docs/example.md",
        "services/docs/AGENTS.md",
        "meiva_builtins/skills/meiva-guide/docs/SKILL.md",
        "services/services.md",
    ]
    for path in checkout_paths:
        _write(repo_root, path)
    checkout = test_selector.load_checkout(repo_root)
    for path in checkout_paths:
        kind = test_selector.classify_path(path, checkout)
        assert kind is test_selector.PathClass.PACKAGE, path
        assert test_selector.select_tests([path], repo_root=repo_root).decision != "SKIP", path


def test_the_registry_tests_of_the_real_repository_are_pinned() -> None:
    pinned = test_selector.tree_scan_tests(Path(__file__).resolve().parents[2])
    assert {
        "base/telemetry/events/tests/test_emit_sites_declared.py",
        "tests/components/cli/test_main_dispatch_contract.py",
        "tests/components/base/test_crash_row_writers.py",
        "tests/integration/test_impersonation_audit_root_inventory.py",
    } <= pinned


# meiva:note
# A test that starts `python -m package` runs `package/__main__.py`: the launch must carry the edge
# to the entry module, or a change to what the process imports selects none of the tests that run it
# (the node gateway tests start `-m cli` and the host runtime, and went unselected for that reason).
def test_a_test_that_launches_a_package_depends_on_what_its_entry_module_imports(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    _write(tmp_path, "cli/__init__.py", "")
    _write(tmp_path, "cli/__main__.py", "from cli import commands\n")
    _write(tmp_path, "cli/commands.py", "")
    _write(
        tmp_path,
        "tests/unit/test_process.py",
        "import subprocess, sys\n"
        "\n"
        "def test_process():\n"
        "    subprocess.run([sys.executable, '-m', 'cli', 'agents'])\n",
    )

    impact = test_impact.build_impact(tmp_path, frozenset({"tests/unit/test_process.py"}))

    assert impact.runtime_tests("cli/__main__.py") == {"tests/unit/test_process.py"}
    assert impact.runtime_tests("cli/commands.py") == {"tests/unit/test_process.py"}
