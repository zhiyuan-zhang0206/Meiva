from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _jobs(name: str) -> dict[str, Any]:
    document = yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return cast("dict[str, Any]", document["jobs"])


def _step(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


def test_a_release_is_started_by_a_person_and_only_from_main() -> None:
    document = yaml.safe_load((_WORKFLOWS / "release-client.yml").read_text(encoding="utf-8"))
    assert set(document[True]) == {"workflow_dispatch"}
    assert _jobs("release-client.yml")["plan"]["if"] == "github.ref == 'refs/heads/main'"


def test_each_app_is_packaged_only_when_the_plan_asks_for_it() -> None:
    jobs = _jobs("release-client.yml")
    for job_name, output, workflow in (
        ("release-app", "package_app", "release-app.yml"),
        ("release-android", "package_android", "release-android.yml"),
    ):
        job = jobs[job_name]
        assert job["needs"] == ["plan"]
        assert job["if"] == f"needs.plan.outputs.{output} == 'true'"
        assert job["uses"] == f"./.github/workflows/{workflow}"
        assert job["with"] == {"target_sha": "${{ github.sha }}", "require_signing": True}
        assert job["secrets"] == "inherit"


def test_unified_release_waits_for_successful_client_builds() -> None:
    job = _jobs("release-client.yml")["publish-client-release"]
    assert set(job["needs"]) == {"release-app", "release-android"}
    assert "!cancelled() && !failure()" in job["if"]
    assert (
        "needs.release-app.result == 'success' || needs.release-android.result == 'success'"
        in job["if"]
    )


def test_unified_release_checks_latest_and_creates_an_immutable_release() -> None:
    steps = _jobs("release-client.yml")["publish-client-release"]["steps"]
    stage = _step(steps, "Stage the complete client release")
    tag = _step(steps, "Ensure the client tag identifies the released commit")
    publish = _step(steps, "Publish the client Latest release")
    assert "scripts.host_ops.release.stage_client_release" in stage["run"]
    assert "scripts.host_ops.release.publish_client_release" in publish["run"]
    assert steps.index(stage) < steps.index(tag) < steps.index(publish)
    assert tag["env"]["GH_TOKEN"] == "${{ github.token }}"  # noqa: S105
    assert publish["env"]["GH_TOKEN"] == "${{ github.token }}"  # noqa: S105
    assert publish["env"]["PREVIOUS_LATEST"] == "${{ steps.stage.outputs.latest }}"


@pytest.mark.parametrize(
    ("existing", "create_status", "expected", "said"),
    [
        ("", 0, 0, ""),
        ("", 1, 1, "start a new run from main"),
        ("released", 1, 0, ""),
        ("other", 1, 1, "already identifies other instead of released"),
    ],
)
def test_the_client_tag_names_the_released_commit_or_the_run_stops(
    tmp_path: Path, existing: str, create_status: int, expected: int, said: str
) -> None:
    steps = _jobs("release-client.yml")["publish-client-release"]["steps"]
    script = _step(steps, "Ensure the client tag identifies the released commit")["run"]
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  *POST*) exit {create_status} ;;\n"
        f"  *) printf '%s' '{existing}' ;;\n"
        "esac\n"
    )
    gh.chmod(0o755)
    result = subprocess.run(  # noqa: S603 - the checked-in step with a stand-in gh
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.defpath}",
            "GITHUB_REPOSITORY": "owner/repo",
            "TARGET_SHA": "released",
            "CLIENT_VERSION": "1.0.1234",
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    assert said in result.stdout


def test_client_artifact_download_is_scoped_and_tag_namespaces_are_disjoint() -> None:
    for name, tags, expected in (
        ("release-app.yml", "app-v[0-9]+.[0-9]+.[0-9]+", {"pattern": "app-*"}),
        ("release-android.yml", "android-v[0-9]+.[0-9]+.[0-9]+", {"name": "android-app"}),
    ):
        document = yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))
        assert document[True]["push"]["tags"] == [tags]
        downloads = [
            step["with"]
            for step in document["jobs"]["publish-tag"]["steps"]
            if step.get("uses", "").startswith("actions/download-artifact@")
        ]
        assert len(downloads) == 1
        assert {
            key: downloads[0][key] for key in ("pattern", "name") if key in downloads[0]
        } == expected

    steps = _jobs("release-client.yml")["publish-client-release"]["steps"]
    downloads = [
        step for step in steps if step.get("uses", "").startswith("actions/download-artifact@")
    ]
    assert [(step["if"], step["with"]) for step in downloads] == [
        (
            "needs.release-app.result == 'success'",
            {"pattern": "app-*", "path": "artifacts", "merge-multiple": True},
        ),
        ("needs.release-android.result == 'success'", {"name": "android-app", "path": "artifacts"}),
    ]
