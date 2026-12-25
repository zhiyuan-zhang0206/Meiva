"""Execute the real retry shell with a mock GitHub API; never call the network.

The checked-in ci-rerun script uses modern bash; macOS ships bash
3.2 as /bin/bash, so the runner resolves a modern bash explicitly and this
file skips with a clear reason when only an older one exists on macOS (see
`_resolve_bash`)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TypeGuard

import pytest
import yaml

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

ROOT = Path(__file__).resolve().parents[2]
REPO = "owner/repository"
SHA = "a" * 40
OTHER_SHA = "b" * 40


def _resolve_bash(candidates: tuple[str | None, ...] | None = None) -> str | None:
    """Resolve a bash >= 4 for the checked-in retry script, or None.

    Candidates are probed for their BASH_VERSINFO major. The
    default search: PATH's bash, then the common Homebrew/local prefixes, then
    /bin/bash. Tests pass fake candidates."""
    if candidates is None:
        candidates = (
            shutil.which("bash"),
            "/opt/homebrew/bin/bash",
            "/usr/local/bin/bash",
            "/bin/bash",
        )
    seen: set[str] = set()
    for candidate in candidates:
        if candidate is None or candidate in seen or not os.access(candidate, os.X_OK):
            continue
        seen.add(candidate)
        probe = subprocess.run(  # noqa: S603 — resolved local bash, not untrusted input
            [candidate, "-c", 'echo "${BASH_VERSINFO[0]}"'],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        major = probe.stdout.strip()
        if probe.returncode == 0 and major.isdigit() and int(major) >= 4:
            return candidate
    return None


BASH = _resolve_bash()

# Skip only on macOS: an unusable bash here is the expected 3.2-as-/bin/bash
# case (a clear reason beats 23 phantom failures), while on any other platform
# a missing modern bash is an environment defect that must fail loudly instead
# of silently dropping this file's coverage.
pytestmark = pytest.mark.skipif(
    BASH is None and sys.platform == "darwin",
    reason="the ci-rerun script needs modern bash; macOS ships 3.2 "
    "as /bin/bash — install a modern bash to run this file locally",
)


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def retry_script() -> str:
    # GitHub Actions' `on:` key parses as bool `True` under YAML 1.1 (`yaml.safe_load`).
    workflow = object_of(yaml.safe_load, (ROOT / ".github/workflows/ci-rerun.yml").read_text())
    assert _is_raw_dict(workflow)
    jobs = workflow["jobs"]
    assert is_object_dict(jobs)
    job = jobs["rerun-failed-jobs"]
    assert is_object_dict(job)
    steps = job["steps"]
    assert is_object_list(steps)
    step = steps[0]
    assert is_object_dict(step)
    script = step["run"]
    assert isinstance(script, str)
    return script


def run_retry(
    tmp_path: Path, **overrides: str
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    script = retry_script()
    mock = tmp_path / "gh"
    mock.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['CALL_LOG'], 'a') as log: log.write(json.dumps(args) + '\\n')\n"
        "if os.environ.get('API_FAIL') == '1': sys.exit(1)\n"
        "if '--method' in args: sys.exit(0)\n"
        "endpoint = next(arg for arg in args if arg.startswith('repos/'))\n"
        "if '/pulls/' in endpoint: print(os.environ['PR_RESPONSE'])\n"
        "elif endpoint.endswith('/logs'): print(os.environ['JOB_LOG'])\n"
        "elif '/attempts/1/jobs?' in endpoint: print(os.environ['JOBS'])\n"
        "else: print(os.environ['NEWEST_RUN'])\n"
    )
    mock.chmod(0o700)
    call_log = tmp_path / "calls.jsonl"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.defpath}",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "RUN_ID": "100",
        "RUN_ATTEMPT": "1",
        "RUN_CONCLUSION": "failure",
        "RUN_EVENT": "pull_request",
        "WORKFLOW_NAME": "CI",
        "HEAD_SHA": SHA,
        "HEAD_REPO": REPO,
        "PR_NUMBER": "42",
        "PR_RESPONSE": f"open\t{SHA}\t{REPO}\t{REPO}",
        "JOBS": "543\tPublish static shard pass",
        "JOB_LOG": "##[error]artifact service returned HTTP 503",
        "NEWEST_RUN": "100",
        "CALL_LOG": str(call_log),
        "API_FAIL": "0",
        **overrides,
    }
    assert BASH is not None, "no bash >= 4 resolved for the ci-rerun script"
    result = subprocess.run(  # noqa: S603 — checked-in shell; gh is an isolated mock
        [BASH, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    calls = (
        [json.loads(line) for line in call_log.read_text().splitlines()]
        if call_log.exists()
        else []
    )
    return result, calls


def test_current_head_retries_once(tmp_path: Path) -> None:
    result, calls = run_retry(tmp_path)
    assert result.returncode == 0, result.stderr
    posts = [call for call in calls if "POST" in call]
    assert posts == [
        ["api", "--method", "POST", f"repos/{REPO}/actions/runs/100/rerun-failed-jobs"]
    ]


def test_runner_loss_has_a_single_retry(tmp_path: Path) -> None:
    result, calls = run_retry(
        tmp_path,
        RUN_CONCLUSION="cancelled",
        JOBS="543",
        JOB_LOG="##[error]The runner has lost communication with the server.",
    )
    assert result.returncode == 0, result.stderr
    assert sum("POST" in call for call in calls) == 1


def test_test_failures_are_not_retried_even_when_an_artifact_fault_also_occurred(
    tmp_path: Path,
) -> None:
    result, calls = run_retry(
        tmp_path, JOBS="543\tPublish static shard pass\n544\tRun pytest shard"
    )
    assert result.returncode == 0, result.stderr
    assert not any("POST" in call for call in calls)


@pytest.mark.parametrize(
    "overrides",
    [
        {"PR_RESPONSE": f"open\t{OTHER_SHA}\t{REPO}\t{REPO}"},
        {"PR_RESPONSE": f"open\t{SHA}\tother/repo\t{REPO}"},
        {"RUN_ATTEMPT": "2"},
        {"RUN_EVENT": "push"},
    ],
)
def test_stale_or_unverified_event_never_posts(tmp_path: Path, overrides: dict[str, str]) -> None:
    result, calls = run_retry(tmp_path, **overrides)
    assert result.returncode == 0, result.stderr
    assert not any("POST" in call for call in calls)


def test_api_failure_is_not_permission_to_retry(tmp_path: Path) -> None:
    result, calls = run_retry(tmp_path, API_FAIL="1")
    assert result.returncode != 0
    assert not any("POST" in call for call in calls)
