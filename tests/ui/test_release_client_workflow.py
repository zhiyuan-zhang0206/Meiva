from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
import yaml
from pydantic import TypeAdapter

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
_RELEASE_CLIENT = (_WORKFLOWS / "release-client.yml").resolve()
_RELEASE_APP = (_WORKFLOWS / "release-app.yml").resolve()
_RELEASE_ANDROID = (_WORKFLOWS / "release-android.yml").resolve()
_YAML_DOC = TypeAdapter(dict[object, object])
_STEPS = TypeAdapter(list[dict[str, object]])


def _load_yaml(path: Path) -> dict[object, object]:
    return _YAML_DOC.validate_python(object_of(yaml.safe_load, path.read_text(encoding="utf-8")))


def _jobs(path: Path) -> dict[str, dict[str, object]]:
    document = _load_yaml(path)
    raw_jobs = document["jobs"]
    assert is_object_dict(raw_jobs)
    result: dict[str, dict[str, object]] = {}
    for key, value in raw_jobs.items():
        assert is_object_dict(value)
        result[key] = value
    return result


def _steps(job: dict[str, object]) -> list[dict[str, object]]:
    return _STEPS.validate_python(job["steps"])


def _step(steps: Sequence[dict[str, object]], name: str) -> dict[str, object]:
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


def _step_env(step: dict[str, object]) -> dict[str, object]:
    env = step["env"]
    assert is_object_dict(env)
    return env


def _step_run(step: dict[str, object]) -> str:
    run = step["run"]
    assert isinstance(run, str)
    return run


def test_a_release_is_started_by_a_person_and_only_from_main() -> None:
    document = _load_yaml(_RELEASE_CLIENT)
    triggers = document[True]
    assert is_object_dict(triggers)
    assert set(triggers) == {"workflow_dispatch"}
    assert _jobs(_RELEASE_CLIENT)["plan"]["if"] == "github.ref == 'refs/heads/main'"


def test_each_app_is_packaged_only_when_the_plan_asks_for_it() -> None:
    jobs = _jobs(_RELEASE_CLIENT)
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
    job = _jobs(_RELEASE_CLIENT)["publish-client-release"]
    job_needs = job["needs"]
    assert is_object_list(job_needs)
    assert set(job_needs) == {"release-app", "release-android"}
    condition = job["if"]
    assert isinstance(condition, str)
    assert "!cancelled() && !failure()" in condition
    assert (
        "needs.release-app.result == 'success' || needs.release-android.result == 'success'"
        in condition
    )


def test_unified_release_checks_latest_and_creates_an_immutable_release() -> None:
    steps = _steps(_jobs(_RELEASE_CLIENT)["publish-client-release"])
    stage = _step(steps, "Stage the complete client release")
    tag = _step(steps, "Ensure the client tag identifies the released commit")
    publish = _step(steps, "Publish the client Latest release")
    assert "scripts.host_ops.release.stage_client_release" in _step_run(stage)
    assert "scripts.host_ops.release.publish_client_release" in _step_run(publish)
    assert steps.index(stage) < steps.index(tag) < steps.index(publish)
    assert _step_env(tag)["GH_TOKEN"] == "${{ github.token }}"  # noqa: S105
    assert _step_env(publish)["GH_TOKEN"] == "${{ github.token }}"  # noqa: S105
    assert _step_env(publish)["PREVIOUS_LATEST"] == "${{ steps.stage.outputs.latest }}"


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
    steps = _steps(_jobs(_RELEASE_CLIENT)["publish-client-release"])
    script = _step_run(_step(steps, "Ensure the client tag identifies the released commit"))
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


def _uses_download_artifact(step: dict[str, object]) -> bool:
    uses = step.get("uses")
    return isinstance(uses, str) and uses.startswith("actions/download-artifact@")


def test_client_artifact_download_is_scoped_and_tag_namespaces_are_disjoint() -> None:
    for workflow, tags, expected in (
        (_RELEASE_APP, "app-v[0-9]+.[0-9]+.[0-9]+", {"pattern": "app-*"}),
        (_RELEASE_ANDROID, "android-v[0-9]+.[0-9]+.[0-9]+", {"name": "android-app"}),
    ):
        document = _load_yaml(workflow)
        triggers = document[True]
        assert is_object_dict(triggers)
        push = triggers["push"]
        assert is_object_dict(push)
        assert push["tags"] == [tags]
        publish_steps = _steps(_jobs(workflow)["publish-tag"])
        downloads = [
            step_with
            for step in publish_steps
            if _uses_download_artifact(step) and is_object_dict(step_with := step["with"])
        ]
        assert len(downloads) == 1
        assert {
            key: downloads[0][key] for key in ("pattern", "name") if key in downloads[0]
        } == expected

    steps = _steps(_jobs(_RELEASE_CLIENT)["publish-client-release"])
    downloads = [step for step in steps if _uses_download_artifact(step)]
    assert [(step["if"], step["with"]) for step in downloads] == [
        (
            "needs.release-app.result == 'success'",
            {"pattern": "app-*", "path": "artifacts", "merge-multiple": True},
        ),
        ("needs.release-android.result == 'success'", {"name": "android-app", "path": "artifacts"}),
    ]
