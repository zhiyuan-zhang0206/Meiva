import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SHA = "e2aefdb2e92c68b28b6a9e7ddd11e50e3e97cbe7"
REPO = "owner/repository"

FAKE_GH = """
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
directory = Path(os.environ["FAKE_GH_DIR"])
with (directory / "calls").open("a") as log:
    print(json.dumps(args), file=log)
method = args[args.index("--method") + 1]
endpoint = args[args.index("--method") + 2]
issues = directory / "issues"
rows = json.loads(issues.read_text())

if "/actions/workflows/" in endpoint:
    page = json.loads((directory / "runs").read_text())
    print(json.dumps([page] if "--slurp" in args else page))
elif endpoint.endswith("/jobs"):
    print((directory / Path(endpoint).parent.name).read_text())
elif "/actions/runs/" in endpoint:
    print(json.dumps({"created_at": "2026-12-05T04:43:00Z"}))
elif method == "GET":
    print(json.dumps([rows]))
else:
    if os.environ.get("FAKE_WRITE_ERROR") == "1":
        print("Issue write is temporarily unavailable", file=sys.stderr)
        sys.exit(1)
    fields = dict(value.split("=", 1) for option, value in zip(args, args[1:]) if option == "-f")
    if method == "POST":
        rows.append({"number": len(rows) + 1, "state": "open", **fields})
    else:
        issue = next(issue for issue in rows if issue["number"] == int(endpoint.rsplit("/", 1)[1]))
        issue.update(fields)
    issues.write_text(json.dumps(rows))
"""


@pytest.fixture
def github(tmp_path: Path) -> Path:
    gh = tmp_path / "gh"
    gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
    gh.chmod(0o700)
    (tmp_path / "issues").write_text("[]")
    (tmp_path / "runs").write_text('{"workflow_runs": []}')
    (tmp_path / "calls").touch()
    return tmp_path


def run_shell(
    github: Path, command: list[str], **overrides: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — checked-in shell and a local GitHub fake
        ["bash", *command],
        env={
            **os.environ,
            "PATH": f"{github}:{os.environ['PATH']}",
            "FAKE_GH_DIR": str(github),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/scheduled-audits.yml@refs/heads/main",
            "GITHUB_EVENT_NAME": "schedule",
            "GITHUB_REF_NAME": "main",
            "GITHUB_JOB": "report-secret-scan-history",
            "GITHUB_OUTPUT": str(github / "output"),
            "ISSUE_MARKER": "ci-failure: secret-scan-history",
            "ISSUE_TITLE": "Full-history secret scan failed",
            "CHECK_RESULT": "failure",
            "CHECK_DETAIL": "",
            "SOURCE_RUN_ID": "47480303478",
            "SOURCE_RUN_NUMBER": "401",
            "SOURCE_RUN_ATTEMPT": "1",
            "SOURCE_SHA": SHA,
            **overrides,
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def sync(github: Path, **overrides: str) -> subprocess.CompletedProcess[str]:
    return run_shell(github, [str(ROOT / ".github/actions/sync-ci-issue/sync.sh")], **overrides)


def writes(github: Path) -> list[str]:
    calls: list[list[str]] = [
        json.loads(line) for line in (github / "calls").read_text().splitlines()
    ]
    return [args[args.index("--method") + 1] for args in calls if "POST" in args or "PATCH" in args]


def test_issue_create_deduplicate_update_close_and_reopen(github: Path) -> None:
    for attempt, result in [("1", "failure"), ("1", "failure"), ("2", "failure"), ("3", "success")]:
        observed = sync(github, SOURCE_RUN_ATTEMPT=attempt, CHECK_RESULT=result)
        assert observed.returncode == 0, observed.stderr
    assert writes(github) == ["POST", "PATCH", "PATCH"]
    issues = json.loads((github / "issues").read_text())
    assert len(issues) == 1
    assert issues[0]["state"] == "closed"
    assert issues[0]["state_reason"] == "completed"
    assert f"at `{SHA}`." in issues[0]["body"]
    assert "actions/runs/47480303478/attempts/3" in issues[0]["body"]

    observed = sync(github, SOURCE_RUN_ATTEMPT="4")
    assert observed.returncode == 0, observed.stderr
    issues = json.loads((github / "issues").read_text())
    assert len(issues) == 1
    assert issues[0]["state"] == "open"


def test_late_rerun_respects_newer_check_without_an_issue(github: Path) -> None:
    (github / "runs").write_text(
        json.dumps(
            {
                "workflow_runs": [
                    {
                        "id": 47480304000,
                        "run_number": 402,
                        "head_repository": {"full_name": REPO},
                        "event": "workflow_dispatch",
                    },
                ]
            }
        )
    )
    (github / "47480304000").write_text(
        json.dumps(
            [
                {
                    "jobs": [
                        {
                            "name": "report-secret-scan-history",
                            "status": "completed",
                            "conclusion": "success",
                        },
                    ]
                }
            ]
        )
    )
    observed = sync(github, SOURCE_RUN_ATTEMPT="2")
    assert observed.returncode == 0, observed.stderr
    assert writes(github) == []
    assert "superseded" in observed.stdout


def test_a_newer_other_audit_does_not_supersede_the_scan(github: Path) -> None:
    (github / "runs").write_text(
        json.dumps(
            {
                "workflow_runs": [
                    {
                        "id": 47480304000,
                        "run_number": 402,
                        "head_repository": {"full_name": REPO},
                        "event": "schedule",
                    },
                ]
            }
        )
    )
    (github / "47480304000").write_text(
        json.dumps(
            [
                {
                    "jobs": [
                        {
                            "name": "report-dependency-audit",
                            "status": "completed",
                            "conclusion": "success",
                        },
                        {
                            "name": "report-secret-scan-history",
                            "status": "completed",
                            "conclusion": "skipped",
                        },
                    ]
                }
            ]
        )
    )
    observed = sync(github, SOURCE_RUN_ATTEMPT="2")
    assert observed.returncode == 0, observed.stderr
    assert writes(github) == ["POST"]


def test_failed_issue_write_remains_visible_to_the_runner(github: Path) -> None:
    observed = sync(github, FAKE_WRITE_ERROR="1")
    assert observed.returncode == 1
    assert "Issue write is temporarily unavailable" in observed.stderr


@pytest.mark.parametrize(
    ("attempt", "conclusion", "retry", "expected"),
    [
        ("1", "failure", "success", ""),
        ("1", "failure", "failure", "result=failure\ndetail=The first attempt failed"),
        ("2", "failure", "skipped", "result=failure\ndetail=GitHub conclusion: failure."),
        ("2", "success", "skipped", "result=success\ndetail="),
    ],
)
def test_push_result_before_and_after_retry(
    github: Path,
    attempt: str,
    conclusion: str,
    retry: str,
    expected: str,
) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci-rerun.yml").read_text())
    script = workflow["jobs"]["report-main-result"]["steps"][0]["run"]
    (github / "runs").write_text(
        json.dumps(
            {
                "workflow_runs": [
                    {
                        "id": 47480303478,
                        "run_number": 401,
                        "run_attempt": int(attempt),
                        "conclusion": conclusion,
                    }
                ]
            }
        )
    )
    (github / "output").touch()
    observed = run_shell(
        github,
        ["-c", script],
        SOURCE_RUN="47480303478",
        SOURCE_ATTEMPT=attempt,
        SOURCE_EVENT="push",
        SOURCE_PATH=".github/workflows/release-gate.yml",
        SOURCE_WORKFLOW="291274",
        CONCLUSION=conclusion,
        RERUN_JOB=retry,
    )
    assert observed.returncode == 0, observed.stderr
    output = (github / "output").read_text()
    if expected:
        assert "marker=ci-failure: release-gate-push" in output
        assert expected in output
    else:
        assert output == ""
        assert (github / "calls").read_text() == ""


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("audit-branch-protection", "report-result"),
        ("clock-shift", "report-result"),
        ("random-order", "report-result"),
        ("refresh-test-durations", "report-verdict"),
        ("scheduled-audits", "report-secret-scan-history"),
        ("scheduled-audits", "report-dependency-audit"),
        ("scheduled-audits", "report-dependency-findings"),
    ],
)
def test_reporters_are_main_only_and_cannot_fail_the_source(name: str, key: str) -> None:
    path = ROOT / ".github/workflows" / f"{name}.yml"
    workflow = yaml.safe_load(path.read_text())
    reporter = workflow["jobs"][key]
    assert reporter["continue-on-error"] is True
    assert "github.repository == 'zhiyuan-zhang0206/Meiva'" in reporter["if"]
    assert "github.ref == 'refs/heads/main'" in reporter["if"]
    assert '["schedule","workflow_dispatch"]' in reporter["if"]
    assert reporter["permissions"] == {
        "actions": "read",
        "contents": "read",
        "issues": "write",
    }


def test_dependency_measurement_has_no_issue_write_scope() -> None:
    path = ROOT / ".github/workflows/scheduled-audits.yml"
    workflow = yaml.safe_load(path.read_text())
    measurement = workflow["jobs"]["dependency-audit"]
    assert measurement.get("permissions", workflow["permissions"]) == {"contents": "read"}
    assert "github.ref == 'refs/heads/main'" in measurement["if"]
