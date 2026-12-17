"""CI wiring contracts for backend test selection (enforce + shadow fallback).

Enforce (the default) replaces the 8-shard fan-out with the selected subset on
a SELECTED pull request; shadow keeps the fan-out as the only gate and runs the
subset informationally. The one revert switch is the workflow-level
TEST_SELECTION_MODE value — these tests pin every routing expression that
depends on it, so an edit that decouples the switch from a gate fails here
instead of silently weakening CI.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from scripts.ci import shard_counts

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _workflow() -> dict[str, Any]:
    """Load the workflow while keeping the YAML parser boundary explicit."""
    document = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return cast("dict[str, Any]", document)


def _workflow_jobs() -> dict[str, Any]:
    jobs = _workflow()["jobs"]
    assert isinstance(jobs, dict)
    return cast("dict[str, Any]", jobs)


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [step for step in job["steps"] if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


def _backend_verdict(
    script: str,
    backend: str,
    results: dict[str, str],
    *,
    event_name: str = "workflow_dispatch",
    mode: str = "enforce",
    decision: str = "FULL",
    selector: str = "success",
    run_serial: str = "true",
    run_helper_smoke: str = "true",
    run_host_marks: str = "true",
) -> subprocess.CompletedProcess[str]:
    script = script.replace("${{ needs.classify.outputs.backend }}", backend)
    script = script.replace("${{ needs.classify.outputs.selector }}", selector)
    script = script.replace("${{ needs.classify.outputs.run_serial }}", run_serial)
    script = script.replace("${{ needs.classify.outputs.run_helper_smoke }}", run_helper_smoke)
    script = script.replace("${{ needs.classify.outputs.run_host_marks }}", run_host_marks)
    for job, result in results.items():
        script = script.replace("${{ needs." + job + ".result }}", result)
    assert "${{" not in script
    return subprocess.run(  # noqa: S603 - checked-in verifier over closed test-owned results
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=os.environ
        | {"EVENT_NAME": event_name, "TEST_SELECTION_MODE": mode, "DECISION": decision},
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_backend_verdicts(script: str, dependencies: list[str]) -> None:
    results = dict.fromkeys(["classify", *dependencies], "success")
    non_backend = dict.fromkeys(results, "skipped") | {"classify": "success"}
    for outcome in ("success", "failure", "cancelled", "skipped"):
        actual = _backend_verdict(script, "false", non_backend | {"backend-structure": outcome})
        assert actual.returncode == (0 if outcome == "success" else 1), actual.stdout
        assert "backend-static:" not in actual.stdout
        actual = _backend_verdict(
            script, "false", non_backend | {"classify": outcome, "backend-structure": "success"}
        )
        assert actual.returncode == (0 if outcome == "success" else 1), actual.stdout
    for mode, decision, changes, expected in (
        ("enforce", "FULL", {}, 0),
        ("shadow", "SELECTED", {"backend-shard": "failure"}, 1),
        ("enforce", "SELECTED", {"backend-shard": "skipped"}, 0),
        ("enforce", "SELECTED", {"backend-shard": "failure"}, 1),
        ("enforce", "SELECTED", {"backend-shard": "skipped", "backend-selected": "failure"}, 1),
    ):
        assert (
            _backend_verdict(
                script, "true", results | changes, mode=mode, decision=decision
            ).returncode
            == expected
        )
    _assert_optional_skips(script, results)
    _assert_required_dependencies(script, results)
    _assert_pr_verdicts(script, results)


def _assert_pr_verdicts(script: str, results: dict[str, str]) -> None:
    skipped = (
        "backend-structure",
        "backend-shard",
        "backend-serial",
        "helper-signing-smoke",
        "host-marks",
    )
    pr_skipped = results | dict.fromkeys(skipped, "skipped")
    no_sel = {"backend-selected": "skipped", "backend-static-tests": "skipped"}
    cases: list[tuple[str, str, str, dict[str, str], int]] = [
        ("false", "enforce", "FULL", {"classify": "failure"}, 1),
        ("false", "enforce", "FULL", {"backend-static": "skipped", **no_sel}, 0),
        ("true", "enforce", "SELECTED", {}, 0),
        ("true", "enforce", "FULL", no_sel, 0),
        ("true", "shadow", "SELECTED", no_sel, 0),
        ("true", "enforce", "FULL", {"backend-static": "failure", **no_sel}, 1),
        ("true", "shadow", "SELECTED", {"backend-static": "failure", **no_sel}, 1),
        *(
            ("true", "enforce", "SELECTED", {job: "failure"}, 1)
            for job in ("backend-static", "backend-selected", "backend-static-tests")
        ),
    ]
    for backend, mode, decision, overrides, expected in cases:
        rc = _backend_verdict(
            script,
            backend,
            pr_skipped | overrides,
            event_name="pull_request",
            mode=mode,
            decision=decision,
        ).returncode
        assert rc == expected, (backend, mode, decision, overrides)


def _assert_optional_skips(script: str, results: dict[str, str]) -> None:
    optional_jobs = (
        "backend-serial",
        "helper-signing-smoke",
        "host-marks",
    )
    optional_skipped = results | dict.fromkeys(("backend-shard", *optional_jobs), "skipped")
    lanes_off = dict.fromkeys(("run_serial", "run_helper_smoke", "run_host_marks"), "false")
    actual = _backend_verdict(
        script, "true", optional_skipped, mode="enforce", decision="SELECTED", **lanes_off
    )
    assert actual.returncode == 0, actual.stdout
    for optional_job in optional_jobs:
        for bad_outcome in ("failure", "cancelled"):
            actual = _backend_verdict(
                script,
                "true",
                optional_skipped | {optional_job: bad_outcome},
                mode="enforce",
                decision="SELECTED",
                **lanes_off,
            )
            assert actual.returncode == 1, actual.stdout


def _assert_required_dependencies(script: str, results: dict[str, str]) -> None:
    for job in results:
        for outcome in ("failure", "cancelled", "skipped"):
            actual = _backend_verdict(script, "true", results | {job: outcome})
            # meiva:note
            # FULL has no enforced subset; every required dependency must succeed.
            assert actual.returncode == (0 if job == "backend-selected" else 1), actual.stdout
    # meiva:note
    # The selector step is continue-on-error inside classify; its outcome is an output.
    # A failed or cancelled selector keeps the full net but fails the required check;
    # a skipped one (no PR, or no backend side) is not a failure.
    for selector, expected in (("success", 0), ("skipped", 0), ("failure", 1), ("cancelled", 1)):
        actual = _backend_verdict(script, "true", results, selector=selector)
        assert actual.returncode == expected, (selector, actual.stdout)


def test_enforce_is_the_default_and_classify_republishes_the_mode() -> None:
    """The revert switch is one value; job-level routing cannot read env, so
    the classify job republishes it as an output before anything can fail."""
    document = _workflow()
    assert document["env"]["TEST_SELECTION_MODE"] == "enforce"

    jobs = _workflow_jobs()
    # The selector shares classify's checkout; there is no separate selection job (and no
    # extra runner-queue hop between classify and the shards).
    assert "test-select" not in jobs
    classify = jobs["classify"]
    assert classify["name"] == "classify change"  # a required check name
    assert classify.get("continue-on-error", False) is False
    assert classify["outputs"]["mode"] == "${{ steps.selector.outputs.mode }}"
    assert classify["outputs"]["decision"] == "${{ steps.selector.outputs.decision }}"
    assert classify["outputs"]["selector"] == "${{ steps.selector.outcome }}"
    assert classify["steps"][0]["with"]["fetch-depth"] == 0


def test_selector_step_is_non_fatal_and_computes_its_own_diff() -> None:
    selector_step = _step(_workflow_jobs()["classify"], "Select runtime-impact test subset")
    # A parser failure retains the full net and fails the required backend gate, not
    # the required classify check: the step is non-fatal and its outcome is an output.
    assert selector_step["continue-on-error"] is True
    assert selector_step["id"] == "selector"
    assert selector_step["if"] == (
        "${{ github.event_name == 'pull_request' && steps.decide.outputs.backend == 'true' }}"
    )
    assert 'echo "mode=$TEST_SELECTION_MODE" >> "$GITHUB_OUTPUT"' in selector_step["run"]
    assert '--base-ref "$(cat "$SELECTION_TMP/base.txt")"' in selector_step["run"]
    assert 'git merge-base "$BASE_SHA" HEAD > "$SELECTION_TMP/base.txt"' in selector_step["run"]
    assert '"$(cat "$SELECTION_TMP/base.txt")"...HEAD' in selector_step["run"]


def test_shards_are_skipped_only_on_the_enforced_subset_path(tmp_path: Path) -> None:
    """Full 8-shard fan-out runs outside pull requests when backend applies."""
    shard = _workflow_jobs()["backend-shard"]
    assert shard["needs"] == ["classify"]
    condition = shard["if"]
    # PRs skip the 8-shard fan-out; non-PR runs keep it while respecting run cancellation.
    assert condition == (
        "${{ github.event_name != 'pull_request' && !cancelled() "
        "&& needs.classify.outputs.backend == 'true' }}"
    )
    run = _step(shard, "Run pytest shard")["run"]
    assert "-m scripts.ci.pull_requests.plan_file_shards" in run
    assert "--count 8 --plan tmp/file-shards/plan.json" in run
    assert run.count("--file-shard-check=tmp/file-shards/plan.json") == 2
    assert run.count("--file-shard-group=${{ matrix.group }}") == 2
    assert run.count("--file-shard-execute") == 2
    assert "--splits" not in run
    _assert_shard_failure_verdicts(tmp_path, run)


def _assert_shard_failure_verdicts(root: Path, script: str) -> None:
    """Exercise the actual shell boundary without native services or real timers."""
    binary = root / "bin"
    binary.mkdir()
    timeout = binary / "timeout"
    timeout.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    timeout.chmod(0o755)
    uv = binary / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "path = pathlib.Path('calls.json')\n"
        "calls = json.loads(path.read_text()) if path.exists() else []\n"
        "calls.append(sys.argv[1:])\n"
        "path.write_text(json.dumps(calls))\n"
        "if sys.argv[2] == 'python':\n"
        "    sys.exit(int(os.environ['PLAN_STATUS']))\n"
        "attempt = sum(call[1] == 'pytest' for call in calls)\n"
        "sys.exit(int(os.environ['FIRST_STATUS' if attempt == 1 else 'FINAL_STATUS']))\n"
    )
    uv.chmod(0o755)
    cases = [
        (23, 0, 0, 1, 23, 0),
        (0, 2, 0, 1, 2, 1),
        (0, 3, 0, 1, 3, 1),
        (0, 4, 0, 1, 4, 1),
        (0, 1, 0, 1, 0, 2),
        (0, 1, 19, 1, 19, 2),
        (0, 1, 0, 8, 1, 1),
        (0, 0, 0, 1, 0, 1),
    ]
    for index, (plan_status, first, final, group, expected, attempts) in enumerate(cases):
        directory = root / str(index)
        directory.mkdir()
        env = {
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "PLAN_STATUS": str(plan_status),
            "FIRST_STATUS": str(first),
            "FINAL_STATUS": str(final),
            "GROUP": str(group),
            "COVERAGE_FILE": "coverage-data",
            "GITHUB_OUTPUT": str(directory / "outputs"),
        }
        result = subprocess.run(  # noqa: S603 -- repository shell with test-owned commands
            [
                "bash",
                "--noprofile",
                "--norc",
                "-eo",
                "pipefail",
                "-c",
                script.replace("${{ matrix.group }}", str(group)),
            ],
            cwd=directory,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected, result.stdout + result.stderr
        calls = cast("list[list[str]]", json.loads((directory / "calls.json").read_text()))
        assert len(calls) == 1 + attempts
        assert sum(call[1] == "python" for call in calls) == 1


def test_subset_job_gates_only_in_enforce() -> None:
    subset = _workflow_jobs()["backend-selected"]
    assert subset["needs"] == ["classify"]
    assert subset["continue-on-error"] == "${{ needs.classify.outputs.mode != 'enforce' }}"
    assert subset["if"] == (
        "${{ github.event_name == 'pull_request' && needs.classify.outputs.backend == 'true' "
        "&& needs.classify.outputs.decision == 'SELECTED' }}"
    )
    # meiva:note
    # A matrix job's outputs would be whichever shard finished last: the verdict is its result.
    assert "outputs" not in subset
    run_step = _step(subset, "Run selected pytest subset")
    assert "continue-on-error" not in run_step
    assert 'exit "$status"' in run_step["run"]
    assert '-m "not flaky" -n 4' in run_step["run"]
    assert "--junit-xml=tmp/junit-backend-selected-${{ matrix.group }}.xml" in run_step["run"]


# meiva:note
# The `-o` ini overrides of the first pytest invocation in a run script.
def _pytest_overrides(script: str) -> list[str]:
    invocation = script[script.index("uv run pytest") :]
    return re.findall(r"-o (\S+)", invocation.split("2>&1", maxsplit=1)[0])


def test_subset_matrix_comes_from_classify_and_each_shard_has_the_full_shards_limit() -> None:
    jobs = _workflow_jobs()
    subset, full, classify = jobs["backend-selected"], jobs["backend-shard"], jobs["classify"]
    assert subset["strategy"]["fail-fast"] is False
    assert subset["strategy"]["matrix"]["group"] == (
        "${{ fromJSON(needs.classify.outputs.groups || '[1]') }}"
    )
    assert subset["name"] == (
        "backend selected subset (${{ matrix.group }}/${{ needs.classify.outputs.shards }})"
    )
    assert subset["timeout-minutes"] == full["timeout-minutes"]
    assert classify["outputs"]["shards"] == "${{ steps.selector.outputs.shards }}"
    assert classify["outputs"]["groups"] == "${{ steps.selector.outputs.groups }}"
    # meiva:note
    # One environment string at Linux's 128 KB limit held the whole list: it is an artifact now.
    assert "tests" not in classify["outputs"]
    assert "TESTS" not in subset.get("env", {})


def test_the_full_fanout_width_is_the_sizing_constant() -> None:
    full = _workflow_jobs()["backend-shard"]
    width = shard_counts.FULL_FANOUT_SHARDS
    assert full["strategy"]["matrix"]["group"] == list(range(1, width + 1))
    assert full["name"] == f"backend shard (${{{{ matrix.group }}}}/{width})"
    assert f"--count {width} --plan" in _step(full, "Run pytest shard")["run"]


def test_subset_shards_plan_and_execute_like_the_full_shards_over_the_published_list() -> None:
    jobs = _workflow_jobs()
    subset, full, classify = jobs["backend-selected"], jobs["backend-shard"], jobs["classify"]
    run = _step(subset, "Run selected pytest subset")["run"]
    full_run = _step(full, "Run pytest shard")["run"]
    assert "shards=${{ needs.classify.outputs.shards }}\n" in run
    assert '--count "$shards" --files-from tmp/selected/tests.txt' in run
    assert "--file-shard-group=${{ matrix.group }}" in run
    # meiva:note
    # The plan digest compares the pytest overrides of planning and execution, so the executor
    # must carry the full shards' overrides.
    assert _pytest_overrides(run) == _pytest_overrides(full_run) != []
    published = _step(classify, "Publish the selected test list")
    downloaded = _step(subset, "Download the selected test list")
    assert published["with"]["name"] == downloaded["with"]["name"] == "selected-tests"
    assert downloaded["with"]["path"] == "tmp/selected"
    assert published["with"]["path"].endswith("/selected-tests/")
    assert (
        _step(subset, "Restore the test durations")["with"]["key"]
        == _step(full, "Restore the test durations")["with"]["key"]
    )


def test_classify_publishes_the_shard_matrix_and_the_list() -> None:
    script = _step(_workflow_jobs()["classify"], "Select runtime-impact test subset")["run"]
    assert 'lines.append(f"shards={shards}")' in script
    assert 'lines.append(f"groups={json.dumps(list(range(1, shards + 1)))}")' in script
    assert 'shards = selection["shards"]' in script
    assert 'Path(os.environ["RUNNER_TEMP"]) / "selected-tests" / "tests.txt"' in script
    assert 'for test in selection["tests"]' in script
    assert "tests={" not in script


@pytest.mark.parametrize(
    ("plan_status", "pytest_status", "expected", "pytest_runs"),
    [(0, 0, 0, 1), (0, 1, 1, 1), (0, 4, 4, 1), (23, 0, 23, 0)],
)
# meiva:note
# The repository's own shell over fake `uv` and `timeout` commands the test owns: no input
# reaches a shell, and no real toolchain, service or timer runs.
def test_subset_shard_fails_on_planning_or_pytest(
    tmp_path: Path, plan_status: int, pytest_status: int, expected: int, pytest_runs: int
) -> None:
    script = _step(_workflow_jobs()["backend-selected"], "Run selected pytest subset")["run"]
    binary = tmp_path / "bin"
    binary.mkdir()
    timeout = binary / "timeout"
    timeout.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    timeout.chmod(0o755)
    uv = binary / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "path = pathlib.Path('calls.json')\n"
        "calls = json.loads(path.read_text()) if path.exists() else []\n"
        "calls.append(sys.argv[1:])\n"
        "path.write_text(json.dumps(calls))\n"
        "if sys.argv[2] == 'python':\n"
        "    pathlib.Path('tmp/file-shards/plan.json').write_text(json.dumps({'groups': [{}, {}]}))\n"
        "sys.exit(int(os.environ['PLAN_STATUS' if sys.argv[2] == 'python' else 'PYTEST_STATUS']))\n"
    )
    uv.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    closed = script.replace("${{ needs.classify.outputs.shards }}", "2").replace(
        "${{ matrix.group }}", "1"
    )
    assert "${{" not in closed
    result = subprocess.run(  # noqa: S603
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", closed],
        cwd=work,
        env=os.environ
        | {
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "PLAN_STATUS": str(plan_status),
            "PYTEST_STATUS": str(pytest_status),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    calls = cast("list[list[str]]", json.loads((work / "calls.json").read_text()))
    assert sum(call[1] == "pytest" for call in calls) == pytest_runs
    plan = next(call for call in calls if call[1] == "python")
    assert "--files-from" in plan and plan[plan.index("--count") + 1] == "2"
    assert all("--file-shard-group=1" in call for call in calls if call[1] == "pytest")


@pytest.mark.parametrize(("group", "planned"), [(1, True), (2, False)])
# meiva:note
# The repository's own shell over a fake `uv` and `timeout` the test owns, as above. One native
# file and two shards: group 1 plans a single group and group 2 reports an empty subset.
def test_subset_with_fewer_native_files_than_shards(
    tmp_path: Path, group: int, *, planned: bool
) -> None:
    script = _step(_workflow_jobs()["backend-selected"], "Run selected pytest subset")["run"]
    binary = tmp_path / "bin"
    binary.mkdir()
    timeout = binary / "timeout"
    timeout.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    timeout.chmod(0o755)
    uv = binary / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "path = pathlib.Path('calls.json')\n"
        "calls = json.loads(path.read_text()) if path.exists() else []\n"
        "calls.append(sys.argv[1:])\n"
        "path.write_text(json.dumps(calls))\n"
        "if sys.argv[2] == 'python':\n"
        "    pathlib.Path('tmp/file-shards/plan.json').write_text(json.dumps({'groups': [{}]}))\n"
    )
    uv.chmod(0o755)
    work = tmp_path / "work"
    selected = work / "tmp" / "selected"
    selected.mkdir(parents=True)
    _ = (selected / "tests.txt").write_text("a/test_native.py\nb/test_static.py\n")
    _ = (selected / "static-1.txt").write_text("b/test_static.py\n")
    output = tmp_path / "github-output"
    closed = script.replace("${{ needs.classify.outputs.shards }}", "2").replace(
        "${{ matrix.group }}", str(group)
    )
    result = subprocess.run(  # noqa: S603
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", closed],
        cwd=work,
        env=os.environ
        | {"PATH": str(binary) + os.pathsep + os.environ["PATH"], "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls_file = work / "calls.json"
    if planned:
        calls = cast("list[list[str]]", json.loads(calls_file.read_text()))
        plan = next(call for call in calls if call[1] == "python")
        assert plan[plan.index("--count") + 1] == "1"
        assert not output.exists() or "empty=true" not in output.read_text()
    else:
        assert not calls_file.exists()
        assert "empty=true" in output.read_text()
        assert (work / f"tmp/junit-backend-selected-{group}.xml").is_file()


def test_zero_execution_never_reads_green() -> None:
    guard = _step(_workflow_jobs()["backend-selected"], "Validate native test results")
    assert guard["if"] == "${{ !cancelled() }}"
    assert guard["uses"] == "./.github/actions/require-test-gate"
    assert guard["with"]["junit-patterns"] == (
        '["tmp/junit-backend-selected-${{ matrix.group }}.xml"]'
    )


def test_subset_and_shard_native_gates_have_the_same_shape() -> None:
    jobs = _workflow_jobs()
    subset_gate = _step(jobs["backend-selected"], "Validate native test results")
    shard_gate = _step(jobs["backend-shard"], "Validate native test results")
    assert subset_gate["uses"] == shard_gate["uses"] == "./.github/actions/require-test-gate"
    assert subset_gate["if"] == shard_gate["if"] == "${{ !cancelled() }}"
    assert "TRUNK" not in str(subset_gate) + str(shard_gate)
    assert shard_gate["with"]["latest-report"] == "true"


def test_aggregator_requires_whichever_pytest_path_ran() -> None:
    """One required check fans in both paths: the selected subset under
    enforce+SELECTED, the full fan-out otherwise."""
    aggregator = _workflow_jobs()["backend"]
    assert aggregator["needs"] == [
        "classify",
        "backend-static",
        "backend-static-tests",
        "backend-structure",
        "backend-shard",
        "backend-selected",
        "backend-serial",
        "helper-signing-smoke",
        "host-marks",
    ]
    assert aggregator["if"] == (
        "${{ !cancelled() && (github.event_name != 'pull_request' || "
        "github.event.pull_request.draft == false) }}"
    )
    verify = _step(aggregator, "Verify backend job results")["run"]
    assert '"$EVENT_NAME" = "pull_request"' in verify
    assert '"$TEST_SELECTION_MODE" = "enforce"' in verify
    assert '"$DECISION" = "SELECTED"' in verify
    assert 'check backend-selected "${{ needs.backend-selected.result }}"' in verify
    assert 'check backend-shard "${{ needs.backend-shard.result }}"' in verify
    assert verify.index('if [ "$EVENT_NAME" = "pull_request" ]; then') < (
        verify.index('check backend-structure "${{ needs.backend-structure.result }}"')
    )
    _assert_backend_verdicts(verify, aggregator["needs"][1:])


def test_backend_admission_preserves_draft_skip_and_propagates_classify_failure() -> None:
    condition = _workflow_jobs()["backend"]["if"].removeprefix("${{").removesuffix("}}")
    for event_name, draft, cancelled, expected in (
        ("pull_request", True, False, False),  # draft PR
        ("pull_request", False, False, True),
        ("pull_request", False, True, False),
        ("schedule", False, False, True),  # non-PR runs always evaluate backend admission
        ("workflow_dispatch", True, False, True),
        ("schedule", False, True, False),
    ):
        closed = condition.replace("!cancelled()", "0 == 1" if cancelled else "1 == 1")
        closed = closed.replace("github.event_name", repr(event_name))
        closed = closed.replace("github.event.pull_request.draft", "true" if draft else "false")
        assert "needs." not in closed
        assert "github." not in closed
        result = subprocess.run(  # noqa: S603 - repository predicate with closed test-owned values
            ["bash", "--noprofile", "--norc", "-c", f"[[ {closed} ]]"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode in (0, 1), result.stderr
        assert (result.returncode == 0) is expected, (event_name, draft, cancelled)


def test_static_contracts_job_has_no_native_toolchain() -> None:
    static_job = _workflow_jobs()["backend-static-tests"]
    assert static_job["needs"] == ["classify"]
    assert static_job["if"] == (
        "${{ needs.classify.outputs.backend == 'true' && "
        "(github.event_name != 'pull_request' || "
        "(needs.classify.outputs.mode == 'enforce' && needs.classify.outputs.decision == 'SELECTED')) }}"
    )
    assert static_job["container"]["options"] == "--init --shm-size=2g"
    assert "needs.classify.outputs.static_matrix" in static_job["strategy"]["matrix"]
    assert "continue-on-error" not in static_job
    assert not any(
        step.get("uses")
        in {"./.github/actions/install-pg-redis", "./.github/actions/vendor-pg-runtime"}
        for step in static_job["steps"]
    )


def test_native_validation_remains_in_its_own_job() -> None:
    native_steps = {step.get("name") for step in _workflow_jobs()["backend-static"]["steps"]}
    assert {
        "Validate native Grafana alert provisioning and Trace navigation (no Docker)",
        "Run pyright",
        "Run ruff check",
    } <= native_steps


def test_static_contracts_run_once_outside_the_native_data_plane() -> None:
    jobs = _workflow_jobs()
    static = _step(jobs["backend-static-tests"], "Run static pytest contracts")
    assert static["if"] == "needs.classify.outputs.backend == 'true'"
    assert "--test-environment=static" in static["run"]
    assert "--junit-xml=tmp/junit-backend-static-${{ matrix.group }}.xml" in static["run"]
    assert "-o junit_family=xunit1" in static["run"]
    assert "continue-on-error" not in static
    assert (
        sum(
            str(step.get("run", "")).count("--junit-xml=tmp/junit-backend-static")
            for job in jobs.values()
            for step in job["steps"]
        )
        == 1
    )
    # meiva:note
    # The hook-script scratch-home test runs on every pull request, whatever the diff selects: the
    # rule it guards is cross-cutting, and five seconds does not justify a job of its own.
    hook = _step(
        jobs["backend-structure"], "Every hook script enters a scratch home before application code"
    )
    assert "if" not in hook
    assert "scripts/tests/test_hooks_scratch_home.py" in hook["run"]
    for job, name in (
        ("backend-shard", "Run pytest shard"),
        ("backend-selected", "Run selected pytest subset"),
        ("backend-serial", "Run flaky pytest bucket serially"),
    ):
        run = _step(jobs[job], name)["run"]
        assert run.count("--omit-static-tests") == run.count("uv run pytest") > 0


@pytest.mark.parametrize("mode", ["enforce", "shadow"])
@pytest.mark.parametrize("decision", ["FULL", "SELECTED"])
@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped"])
def test_static_test_failure_reaches_every_backend_pytest_path(
    mode: str, decision: str, outcome: str
) -> None:
    aggregator = _workflow_jobs()["backend"]
    results = dict.fromkeys(aggregator["needs"], "success")
    results["backend-static-tests"] = outcome
    if mode == "enforce" and decision == "SELECTED":
        results["backend-shard"] = "skipped"
    verify = _step(aggregator, "Verify backend job results")["run"]
    actual = _backend_verdict(verify, "true", results, mode=mode, decision=decision)
    assert actual.returncode == 1, actual.stdout
    assert f"backend-static-tests: {outcome}" in actual.stdout


def test_coverage_gate_stays_on_the_full_fanout() -> None:
    coverage = _step(_workflow_jobs()["backend"], "Combine coverage + gate")
    assert coverage["if"] == (
        "${{ github.event_name != 'pull_request' && needs.classify.outputs.backend == 'true' "
        "&& !(env.TEST_SELECTION_MODE == 'enforce'"
        " && needs.classify.outputs.decision == 'SELECTED') }}"
    )


def test_shadow_report_stands_down_under_enforce() -> None:
    """The comparison report needs a full pytest result; under enforce a
    SELECTED PR has none, so the report only runs in shadow mode."""
    jobs = _workflow_jobs()
    report = jobs["test-selection-shadow-report"]
    assert "needs.classify.outputs.mode != 'enforce'" in report["if"]
    assert report["needs"] == [
        "classify",
        "backend",
        "backend-shard",
        "backend-selected",
    ]
    report_step = report["steps"][0]
    assert report_step["env"] == {
        "FULL_BACKEND_RESULT": "${{ needs.backend.result }}",
        "FULL_PYTEST_RESULT": "${{ needs.backend-shard.result }}",
        "SUBSET_RESULT": "${{ needs.backend-selected.result }}",
        "DECISION": "${{ needs.classify.outputs.decision }}",
        "REASON": "${{ needs.classify.outputs.reason }}",
        "EST_SECONDS": "${{ needs.classify.outputs.est_seconds }}",
        "FULL_EST_SECONDS": "${{ needs.classify.outputs.full_est_seconds }}",
        "PR_NUMBER": "${{ github.event.pull_request.number }}",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    }
    assert '"$FULL_PYTEST_RESULT" = "failure"' in report_step["run"]


def test_the_retired_shadow_job_name_is_gone() -> None:
    """backend-selected-shadow became backend-selected when the job gained its
    enforce role; a leftover reference would dangle."""
    assert "backend-selected-shadow" not in _WORKFLOW.read_text(encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(  # noqa: S603 -- fixed git commands over test-owned paths
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=CI test",
            "-c",
            "user.email=ci@test.invalid",
            *args,
        ],
        text=True,
    ).strip()


def _changed_repo(repo: Path, paths: tuple[str, ...]) -> str:
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    for path in paths:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("changed\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "changed")
    return base


def test_heavy_linux_jobs_run_in_digest_pinned_ghcr_runner_container() -> None:
    jobs = _workflow_jobs()
    heavy_jobs = (
        "backend-static-tests",
        "backend-shard",
        "backend-selected",
        "backend-serial",
        "e2e",
    )
    for job_name in heavy_jobs:
        job = jobs[job_name]
        container = job["container"]
        assert container["image"].startswith("ghcr.io/zhiyuan-zhang0206/meiva-ci-runner@sha256:"), (
            job_name
        )
        assert container["options"] == "--init --shm-size=2g", job_name
        assert job["defaults"]["run"]["shell"] == "bash", job_name
        uses_vendored_cache = any(
            step.get("uses") == "./.github/actions/vendor-pg-runtime" for step in job["steps"]
        )
        assert not uses_vendored_cache, job_name
        for step in job["steps"]:
            uses = str(step.get("uses", ""))
            assert "./.github/actions/install-pg-redis" not in uses
            assert "./.github/actions/install-playwright-deps" not in uses
            assert "astral-sh/setup-uv" not in uses
            assert "actions/setup-node" not in uses
            assert "pnpm/action-setup" not in uses


def test_native_classify_step_preserves_document_and_dispatch_routing(tmp_path: Path) -> None:
    step = _step(_workflow_jobs()["classify"], "Classify changed paths")
    assert step["env"]["HEAD_REF"] == "${{ github.head_ref }}"
    doc = "scripts/lint/docs/lint.md"
    cases = [
        ("pull_request", "codex/docs", (doc,), ("false", "false")),
        ("pull_request", "codex/mixed", (doc, "scripts/tests/test_x.py"), ("false", "true")),
        (
            "pull_request",
            "codex/frontend-docs",
            ("ui/web/src/docs/page.md",),
            ("false", "false"),
        ),
        (
            "pull_request",
            "codex/test-data",
            ("ui/web/tests/docs/data.md",),
            ("true", "false"),
        ),
        ("workflow_dispatch", "", (doc,), ("true", "true")),
        ("schedule", "", (doc,), ("true", "true")),
    ]
    for index, (event, head_ref, paths, expected) in enumerate(cases):
        repo = tmp_path / f"repo-{index}"
        base = _changed_repo(repo, paths)
        output = tmp_path / f"outputs-{index}"
        _run_classify(
            step["run"], repo, base, output, event=event, head_ref=head_ref
        ).check_returncode()
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert (values["frontend"], values["backend"]) == expected, (event, head_ref, paths)


def _run_classify(
    script: str, repo: Path, base: str, output: Path, *, event: str, head_ref: str
) -> subprocess.CompletedProcess[str]:
    environment = os.environ | {
        "EVENT": event,
        "HEAD_REF": head_ref,
        "BASE_SHA": base,
        "GITHUB_OUTPUT": str(output),
        "PYTHONPATH": str(_REPO_ROOT),
        "TMPDIR": str(output.parent),
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
    }
    result = subprocess.run(  # noqa: S603 -- checked-in workflow over test-owned inputs
        ["bash", "-eu", "-c", script],
        cwd=repo,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert not list(output.parent.glob("meiva-classify.*")), "classify scratch leaked after exit"
    return result


def test_native_classify_routes_document_resources_and_propagates_analysis_errors(
    tmp_path: Path,
) -> None:
    step = _step(_workflow_jobs()["classify"], "Classify changed paths")
    for index, source in enumerate(
        (
            'from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n(ROOT / "docs/runtime.md").read_text()\n',
            "def syntax error\n",
        )
    ):
        repo = tmp_path / f"repo-{index}"
        _changed_repo(repo, ("docs/runtime.md",))
        (repo / "tests").mkdir()
        (repo / "tests/test_document.py").write_text(source)
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "base reader")
        base = _git(repo, "rev-parse", "HEAD")
        (repo / "docs/runtime.md").write_text("updated runtime input\n")
        _git(repo, "commit", "-qam", "document input")
        assert _git(repo, "diff", "--name-only", base, "HEAD") == "docs/runtime.md"
        output = tmp_path / f"outputs-{index}"
        result = _run_classify(
            step["run"], repo, base, output, event="pull_request", head_ref="codex/docs"
        )
        if index == 0:
            result.check_returncode()
            assert dict(line.split("=", 1) for line in output.read_text().splitlines()) == {
                "frontend": "false",
                "backend": "true",
            }
        else:
            assert result.returncode != 0
            assert "SyntaxError" in result.stderr
